"""
ocr_jobs.py -- the web side of Gemini OCR: upload staging, the "already OCR'd?" check,
background jobs with a timestamped live log, Stop / Continue, and reprocessing of files that
are already stored in Recall.

Smart reading
-------------
A PDF that already contains real, copyable text is NOT put through Gemini: its text is read
directly. Only scanned or handwritten pages go to Gemini (see gemini_ocr._native_ok).

Jobs survive stopping, a Gemini limit, closing Recall and crashes
------------------------------------------------------------------
Every job is written to _ocr_work/jobs/<id>.json (its file list, options, which files are done)
and its uploaded files are kept in _ocr_work/jobs/<id>/files until the job is finished. The
page-by-page progress of each PDF lives in _ocr_work/<fingerprint>.json (see gemini_ocr.py).
So "Continue" picks up at the first unfinished file AND, inside a PDF, at the first unread page.

A job ends in one of these states
  running      working now
  done         finished (items that could not be read completely stay listed, retry = Continue)
  stopped      you pressed Stop
  paused       every Gemini key reached its limit (or none is set up); Continue later
  interrupted  Recall was closed or crashed while it was running

Only one OCR job runs at a time (protects the Gemini quota and this PC's RAM).
"""

import os
import re
import json
import time
import uuid
import shutil
import logging
import threading
from datetime import datetime
from typing import Dict, List, Optional

from flask import request, jsonify, session, render_template

from ocr import gemini_ocr
from ai import gemini_pool
from ocr import ocr_registry
from ocr import ocr_sidecar
from ingest import images as images_module
from core import search as search_engine
from utils.util_names import ascii_filename

log = logging.getLogger("recall")
from utils import paths
BASE_DIR = paths.ROOT
TEMP_ROOT = paths.TEMP_DIR
JOBS_DIR = os.path.join(paths.OCR_WORK_DIR, "jobs")

STAGES: Dict[str, Dict] = {}
JOBS: Dict[str, Dict] = {}
_active = {"job_id": None}
_lock = threading.RLock()
STAGE_TTL = 3 * 60 * 60
MAX_LOG_LINES = 4000
_PAGE_OK = re.compile(r"^Page \d+/\d+: \d+ chars via gemini")


# ── Small helpers ───────────────────────────────────────────────────
def _rmtree(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


def _sweep() -> None:
    now = time.time()
    for tok in [t for t, s in STAGES.items() if now - s["created"] > STAGE_TTL]:
        _rmtree(STAGES.pop(tok)["dir"])


def _parse_options(raw: Dict) -> Dict:
    raw = raw or {}
    o = {
        "mode": raw.get("mode") if raw.get("mode") in ("handwritten", "printed", "auto") else "handwritten",
        "verify": bool(raw.get("verify", True)),
        "punctuation": bool(raw.get("punctuation", True)),
        "use_native_text": bool(raw.get("use_native_text", True)),
        "polish_quotes": bool(raw.get("polish_quotes", False)),
    }
    try:
        o["dpi"] = int(raw.get("dpi") or 0)
    except Exception:
        o["dpi"] = 0
    try:
        o["min_interval"] = max(0.5, float(raw.get("min_interval") or 1.0))
    except Exception:
        o["min_interval"] = 1.0
    return o


def _gemini_ready() -> bool:
    return gemini_pool.has_slots("ocr")


def _clock(ts: Optional[float]) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M") if ts else ""


def _unique_dest(directory: str, safe: str, sha: str) -> str:
    """Path for `safe` in `directory`; a DIFFERENT file with the same name gets a short code added."""
    dest = os.path.join(directory, safe)
    if os.path.exists(dest):
        try:
            if ocr_registry.sha256_file(dest) == sha:
                return dest                       # same content: re-OCR replaces it in place
        except Exception:
            pass
        stem, ext = os.path.splitext(safe)
        dest = os.path.join(directory, f"{stem}_{sha[:8]}{ext}")
    return dest


def _touch_pdf_and_cache(pdf_path: str) -> None:
    """Make search notice the new text: new modified-time + drop the old cached text."""
    try:
        os.utime(pdf_path, None)
    except Exception:
        pass
    try:
        cp = search_engine._cache_path_for(pdf_path)
        if os.path.exists(cp):
            os.remove(cp)
    except Exception:
        pass


# ── Job record (runtime dict, persisted to disk) ────────────────────
def _job_file(jid: str) -> str:
    return os.path.join(JOBS_DIR, jid + ".json")


def _persist(job: Dict) -> None:
    try:
        os.makedirs(JOBS_DIR, exist_ok=True)
        data = {k: job[k] for k in ("id", "kind", "username", "created", "state", "pause_reason", "retry_at",
                                    "options", "collection", "files_dir", "items", "summary")}
        data["log_tail"] = job["log"][-200:]
        data["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        tmp = _job_file(job["id"]) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, _job_file(job["id"]))
    except Exception as e:
        log.warning(f"Could not save OCR job {job.get('id')}: {e}")


def _runtime(data: Dict) -> Dict:
    job = dict(data)
    job.update(cancel=threading.Event(), log=list(data.get("log_tail", [])), page=None, current="",
               started=time.time(), indexing=False)
    job.setdefault("pause_reason", "")
    job.setdefault("retry_at", None)
    return job


def _get_job(jid: str) -> Optional[Dict]:
    with _lock:
        if jid in JOBS:
            return JOBS[jid]
        try:
            with open(_job_file(jid), "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return None
        for it in data.get("items", []):               # jobs saved before the folder tidy-up
            if isinstance(it, dict) and it.get("path"):
                it["path"] = paths.translate_legacy(it["path"])
        if data.get("files_dir"):
            data["files_dir"] = paths.translate_legacy(data["files_dir"])
        JOBS[jid] = _runtime(data)
        return JOBS[jid]


def _new_job(username: str, kind: str, items: List[Dict], options: Dict, collection: str = "",
             files_dir: str = "") -> Dict:
    job = _runtime({"id": uuid.uuid4().hex[:12], "kind": kind, "username": username, "created": time.time(),
                    "state": "running", "options": options, "collection": collection,
                    "files_dir": files_dir, "items": items, "summary": ""})
    JOBS[job["id"]] = job
    return job


def _counts(job: Dict) -> Dict:
    c = {"done": 0, "skipped": 0, "partial": 0, "failed": 0, "pending": 0}
    for it in job["items"]:
        c[it["status"]] = c.get(it["status"], 0) + 1
    c["total"] = len(job["items"])
    c["remaining"] = c["partial"] + c["failed"] + c["pending"]
    return c


def _say(job: Dict, msg: str, level: str = "info") -> None:
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    if len(job["log"]) < MAX_LOG_LINES:
        job["log"].append(line)
    m = re.match(r"(?:.*?: )?Page (\d+)/(\d+)", msg)
    if m:
        job["page"] = [int(m.group(1)), int(m.group(2))]
        # one console line per 10 normal pages; every page is still in the log FILE at DEBUG level
        if _PAGE_OK.match(msg) and int(m.group(1)) % 10 != 0:
            level = "debug"
    getattr(log, level, log.info)(f"OCR job {job['id']}: {msg}")


def _report(job: Dict):
    return lambda m: _say(job, m)


def _meta(res: Dict, opts: Dict, sha: str, name: str, partial: bool = False) -> Dict:
    st = res.get("stats", {})
    slot = gemini_pool.primary_slot("ocr") or {}
    return {"engine": "gemini", "model": slot.get("model", ""), "mode": opts["mode"], "dpi": opts["dpi"],
            "verify": opts["verify"], "punctuation": opts["punctuation"], "sha256": sha,
            "original_name": name, "pages_gemini": st.get("pages_gemini", 0),
            "pages_native": st.get("pages_native", 0),
            "pages_failed": st.get("pages_failed", []), "partial": partial,
            "total_pages": st.get("pages_total", 0)}


# ── Processing one item ─────────────────────────────────────────────
def _result(status: str, message: str, **extra) -> Dict:
    r = {"status": status, "message": message}
    r.update(extra)
    return r


def _store_pdf_result(item: Dict, dest: str, res: Dict, opts: Dict, destination: str) -> Dict:
    name, sha = item["name"], item["sha"]
    if res.get("error"):
        return _result("failed", res["error"])
    if not res["text"].strip():
        return _result("failed", "No readable text was found on any page.")
    st, complete = res["stats"], res["complete"]
    used_gemini = st["pages_gemini"] > 0
    if used_gemini or not complete:
        ocr_sidecar.save(dest, res["pages"], _meta(res, opts, sha, name, partial=not complete))
        _touch_pdf_and_cache(dest)
    ocr_registry.record(sha, filename=name, kind="pdf", destination=destination, saved_as=os.path.basename(dest),
                        pages=st["pages_total"], chars=len(res["text"]), mode=opts["mode"],
                        gemini=bool(res.get("gemini")), partial=not complete, native_pages=st["pages_native"])
    if not used_gemini and complete:
        return _result("done", f"This PDF already has real text on all {st['pages_native']} page(s): read directly, "
                               f"no Gemini needed ({len(res['text'])} characters).", chars=len(res["text"]))
    msg = (f"{st['pages_total']} page(s), {len(res['text'])} characters; Gemini read {st['pages_gemini']}, "
           f"real text {st['pages_native']}, blank {st['pages_blank']}, requests {st['api_calls']}")
    if st["verify_reconciled"] or st["verify_agree"]:
        msg += f"; double-check agreed on {st['verify_agree']}, settled {st['verify_reconciled']}"
    if st.get("split_reads"):
        msg += f"; {st['split_reads']} page(s) read in bands"
    if st.get("pages_resumed"):
        msg += f"; {st['pages_resumed']} pages continued from earlier progress"
    if not complete:
        msg += f"; PAGES NOT READ: {st['pages_failed']} (Continue retries them)"
    return _result("done" if complete else "partial", msg, chars=len(res["text"]))


def _save_partial_pdf(job: Dict, item: Dict, dest: str) -> None:
    """When a PDF is interrupted, keep the pages read so far searchable."""
    try:
        pages, total = gemini_ocr.partial_pages(item["sha"])
        n = sum(1 for p in pages if p.strip())
        if not n or not os.path.exists(dest):
            return
        meta = {"engine": "gemini", "partial": True, "pages_read": n, "total_pages": total,
                "sha256": item["sha"], "original_name": item["name"], "mode": job["options"]["mode"]}
        ocr_sidecar.save(dest, pages, meta)
        _touch_pdf_and_cache(dest)
        item["message"] = f"stopped with {n}/{total} pages read (kept; Continue resumes there)"
        _say(job, f"{item['name']}: {n}/{total} pages read so far were kept and are already searchable.")
    except Exception as e:
        log.warning(f"Could not keep partial text of {item['name']}: {e}")


def _process_item(job: Dict, item: Dict) -> Dict:
    opts, cancel = job["options"], job["cancel"]
    kind = item["kind"]
    if kind == "pdf":
        if job["kind"] == "new":
            col = job["collection"]
            col_dir = os.path.join(search_engine.COLLECTIONS_DIR, col)
            os.makedirs(col_dir, exist_ok=True)
            dest = item.get("dest") or _unique_dest(col_dir, item["safe"], item["sha"])
            if os.path.abspath(dest) != os.path.abspath(item["path"]) and not os.path.exists(dest):
                shutil.copy2(item["path"], dest)
            destination = f"collection:{col}"
            _say(job, f"{item['name']}: in collection '{col}' as {os.path.basename(dest)}.")
        else:
            dest, destination = item["path"], f"collection:{item['collection']}"
        item["dest"] = dest
        if item.get("fresh"):
            gemini_ocr.clear_checkpoint(item["sha"])
            item["fresh"] = False                      # only the first time; a later Continue must resume
        try:
            res = gemini_ocr.ocr_pdf(dest, opts, _report(job), cancel, sha=item["sha"], resume=True)
        except (gemini_ocr.OcrCancelled, gemini_pool.AllKeysLimited, gemini_pool.NoKeysConfigured):
            _save_partial_pdf(job, item, dest)
            raise
        return _store_pdf_result(item, dest, res, opts, destination)

    if kind == "image":
        res = gemini_ocr.ocr_image(item["path"], opts, _report(job), cancel)
        if res.get("error"):
            return _result("failed", res["error"])
        if not res["text"].strip():
            return _result("failed", "No readable text found in this image." if res["complete"]
                           else "The image could not be read right now (Continue retries it).")
        st = res["stats"]
        if job["kind"] == "new":
            dest = _unique_dest(images_module.IMAGES_DIR, item["safe"], item["sha"])
            saved = images_module.save_image_from_path(item["path"], os.path.basename(dest), ocr_text=res["text"])
            if not saved.get("success"):
                raise RuntimeError(saved.get("error", "could not save the image"))
            saved_as = saved["filename"]
            msg = f"{len(res['text'])} characters saved to the image gallery as {saved_as}"
        else:
            old = images_module._ocr_text_path(item["name"])
            if os.path.exists(old):
                try:
                    shutil.copy2(old, old + ".prev")
                except Exception:
                    pass
            images_module.save_ocr_text(item["name"], res["text"])
            saved_as, msg = item["name"], f"{len(res['text'])} characters (old text kept as a .prev backup)"
        ocr_registry.record(item["sha"], filename=item["name"], kind="image", destination="images", saved_as=saved_as,
                            pages=st["pages_total"], chars=len(res["text"]), mode=opts["mode"],
                            gemini=bool(res.get("gemini")), partial=not res["complete"])
        return _result("done" if res["complete"] else "partial", msg, chars=len(res["text"]))

    # kind == "doc" (docx / txt / md) -- new uploads only
    res = gemini_ocr.ocr_document(item["path"], opts, _report(job), cancel)
    if res.get("error"):
        return _result("failed", res["error"])
    if not res["text"].strip():
        return _result("failed", "The document has no text.")
    col = job["collection"]
    stem = os.path.splitext(item["safe"])[0]
    target = os.path.join(search_engine.COLLECTIONS_DIR, col, ascii_filename(stem, "doc") + ".txt")
    prev = ocr_registry.lookup(item["sha"])
    if os.path.exists(target) and not (prev and prev.get("saved_as") == os.path.basename(target)):
        stem = f"{stem}_{item['sha'][:8]}"
    if not search_engine.add_document(col, stem, res["text"], source="ocr"):
        raise RuntimeError("could not save the text document")
    saved_as = ascii_filename(stem, "doc") + ".txt"
    ocr_registry.record(item["sha"], filename=item["name"], kind="doc", destination=f"collection:{col}",
                        saved_as=saved_as, pages=res["stats"]["pages_total"], chars=len(res["text"]),
                        mode=opts["mode"], gemini=bool(res.get("gemini")) or bool(opts["punctuation"]), partial=False)
    return _result("done", f"{len(res['text'])} characters saved as text document {saved_as}", chars=len(res["text"]))


# ── The job loop ────────────────────────────────────────────────────
def _run_job(job: Dict) -> None:
    cancel = job["cancel"]
    saved_something = False
    job["state"], job["pause_reason"], job["retry_at"] = "running", "", None
    _persist(job)
    try:
        for item in job["items"]:
            if item["status"] in ("done", "skipped"):
                continue
            if cancel.is_set():
                job["state"] = "stopped"
                break
            job["current"], job["page"], job["stage"] = item["name"], None, "reading"
            t0 = time.time()
            if item.get("decision") == "skip" and item.get("dup"):
                d = item["dup"]
                item.update(status="skipped", message=f"Already OCR'd on {d.get('when')}")
                _say(job, f"{item['name']}: skipped -- already read by Gemini on {d.get('when')} "
                          f"(saved as {d.get('saved_as')}).")
                _persist(job)
                continue
            if item.get("decision") == "redo" and item.get("dup") and not item.get("redo_done"):
                _say(job, f"{item['name']}: you chose to read it again from the start.")
                item["fresh"], item["redo_done"] = True, True
            try:
                r = _process_item(job, item)
            except gemini_ocr.OcrCancelled:
                job["state"] = "stopped"
                _say(job, f"{item['name']}: stopped by you. Continue picks up here.")
                break
            except gemini_pool.AllKeysLimited as e:
                job["state"], job["pause_reason"], job["retry_at"] = "paused", str(e), e.retry_at
                _say(job, f"PAUSED -- {e}", "warning")
                break
            except gemini_pool.NoKeysConfigured as e:
                job["state"], job["pause_reason"] = "paused", str(e)
                _say(job, f"PAUSED -- {e}", "warning")
                break
            except Exception as e:
                log.error(f"OCR job {job['id']}: {item['name']} crashed", exc_info=True)
                r = _result("failed", f"{type(e).__name__}: {e}")
            item.update(status=r["status"], message=r["message"])
            if r["status"] in ("done", "partial"):
                saved_something = True
            if r["status"] == "done" and item.get("sha"):
                _mark_done_elsewhere(job["id"], item["sha"])
            _say(job, f"{item['name']}: {r['status'].upper()} -- {r['message']} ({time.time() - t0:.0f}s)",
                 "warning" if r["status"] in ("partial", "failed") else "info")
            _persist(job)
        if job["state"] == "running":
            job["state"] = "done"
    except Exception as e:
        job["state"] = "interrupted"
        job["pause_reason"] = f"{type(e).__name__}: {e}"
        log.error(f"OCR job {job['id']} crashed", exc_info=True)
    finally:
        c = _counts(job)
        secs = int(time.time() - job["started"])
        head = {"stopped": "Stopped by you. ", "paused": "Paused. ", "interrupted": "Interrupted. "}.get(job["state"], "")
        job["summary"] = (f"{head}{c['done']} done, {c['partial']} partly read, {c['skipped']} skipped, "
                          f"{c['failed']} failed, {c['pending']} not started - {secs // 60}m {secs % 60}s.")
        _say(job, "FINISHED: " + job["summary"])
        job["stage"] = job["state"]
        if job["state"] == "done" and c["remaining"] == 0:
            _cleanup_job_files(job)                     # nothing left to continue: remove saved state
        else:
            _persist(job)
        _active["job_id"] = None
        if saved_something:
            threading.Thread(target=_reindex_async, args=(job,), daemon=True).start()


def _mark_done_elsewhere(current_id: str, sha: str) -> None:
    """When a file is finished, any OLDER unfinished job that still lists the same file no longer
    needs it: update that job (and remove it when nothing is left), so the 'Unfinished jobs' list
    never shows work that is already done."""
    try:
        names = os.listdir(JOBS_DIR)
    except FileNotFoundError:
        return
    for fn in names:
        if not fn.endswith(".json") or fn[:-5] == current_id:
            continue
        other = _get_job(fn[:-5])
        if not other or other["state"] == "running":
            continue
        changed = False
        for it in other["items"]:
            if it.get("sha") == sha and it["status"] in ("pending", "failed", "partial"):
                it["status"], it["message"] = "done", "finished by a later job"
                changed = True
        if changed:
            if _counts(other)["remaining"] == 0:
                _cleanup_job_files(other)
                JOBS.pop(other["id"], None)
            else:
                _persist(other)


def _cleanup_job_files(job: Dict) -> None:
    if job.get("files_dir"):
        _rmtree(os.path.dirname(job["files_dir"]))
    try:
        os.remove(_job_file(job["id"]))
    except Exception:
        pass


def _reindex_async(job: Dict) -> None:
    """Index in the background: the job is already finished, you can keep working."""
    job["indexing"] = True
    t0 = time.time()
    try:
        search_engine._last_full_scan = 0.0
        search_engine._ensure_index_fresh()
        _say(job, f"Search index updated in {time.time() - t0:.0f}s (new text is searchable).")
    except Exception as e:
        _say(job, f"Index update problem (it retries on the next search): {e}", "warning")
    finally:
        job["indexing"] = False


def _start(job: Dict) -> None:
    _active["job_id"] = job["id"]
    threading.Thread(target=_run_job, args=(job,), daemon=True).start()


def _busy_response():
    jid = _active["job_id"]
    if jid and jid in JOBS and JOBS[jid]["state"] == "running":
        return jsonify({"success": False, "busy": True, "job_id": jid,
                        "error": "Another OCR job is still running. Wait for it to finish or stop it first."}), 409
    return None


def mark_interrupted_on_startup() -> None:
    """A job still marked 'running' on disk when Recall starts was cut off by a close or crash."""
    try:
        for fn in os.listdir(JOBS_DIR):
            if not fn.endswith(".json"):
                continue
            path = os.path.join(JOBS_DIR, fn)
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if d.get("state") == "running":
                d["state"], d["pause_reason"] = "interrupted", "Recall was closed or crashed while this was running."
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False)
                log.warning(f"OCR job {d.get('id')} was running when Recall last stopped; it is listed as "
                            f"interrupted and can be continued.")
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning(f"Could not check for interrupted OCR jobs: {e}")


# ── Candidates for reprocessing ─────────────────────────────────────
_sha_cache: Dict[str, tuple] = {}


def _image_sha(path: str) -> str:
    st = os.stat(path)
    key = (st.st_mtime, st.st_size)
    c = _sha_cache.get(path)
    if c and c[0] == key:
        return c[1]
    sha = ocr_registry.sha256_file(path)
    _sha_cache[path] = (key, sha)
    return sha


def _candidates() -> List[Dict]:
    """state: done (Gemini read it) | partial (stopped part-way) | text (PDF already has real text,
    no OCR needed) | none (scan/handwriting or unknown, not read by Gemini yet)."""
    items = []
    cks = gemini_ocr.checkpoints_by_path()
    _pdfstate = _load_pdfstate()
    for col in sorted(search_engine.list_collections()):
        col_dir = os.path.join(search_engine.COLLECTIONS_DIR, col)
        for fn in sorted(os.listdir(col_dir)):
            if not fn.lower().endswith(".pdf"):
                continue
            path = os.path.join(col_dir, fn)
            rec = ocr_sidecar.load(path)
            ck = cks.get(os.path.abspath(path))
            prog = ""
            if rec and not rec.get("partial"):
                state = "done"
            elif ck or rec:
                got = ck["done"] if ck else rec.get("pages_read", 0)
                total = ck["total"] if ck else rec.get("total_pages", 0)
                state, prog = "partial", f"{got}/{total} pages"
            else:
                state = "text" if _pdf_text_state_cached(path, _pdfstate) == "text" else "none"
            items.append({"id": f"pdf|{col}|{fn}", "kind": "pdf", "name": fn, "collection": col,
                          "size_mb": round(os.path.getsize(path) / 1048576, 1), "state": state,
                          "progress": prog, "when": (rec or {}).get("saved_at", "")})
    for im in images_module.list_images():
        path = os.path.join(images_module.IMAGES_DIR, im["filename"])
        # An image that already HAS its text file was read before (Gemini or not) -- count it as done and
        # skip the slow hashing of the picture. Hashing is only needed for images without text.
        read = bool(im.get("has_ocr_text"))
        if not read:
            try:
                read = bool(ocr_registry.lookup(_image_sha(path)))
            except Exception:
                read = False
        items.append({"id": f"img|{im['filename']}", "kind": "image", "name": im["filename"],
                      "collection": "(image gallery)", "size_mb": None,
                      "state": "done" if read else "none", "progress": "",
                      "has_text": bool(im.get("has_ocr_text")), "when": ""})
    _save_pdfstate(_pdfstate)
    return items


_PDFSTATE_FILE = os.path.join(paths.OCR_WORK_DIR, "pdf_state_cache.json")


def _load_pdfstate() -> Dict:
    try:
        with open(_PDFSTATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_pdfstate(d: Dict) -> None:
    try:
        os.makedirs(os.path.dirname(_PDFSTATE_FILE), exist_ok=True)
        with open(_PDFSTATE_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception:
        pass


def _pdf_text_state_cached(path: str, cache: Dict) -> str:
    """Opening every PDF on every visit of the OCR page took minutes on the HDD; the answer only changes
    when the file changes, so it is remembered on disk."""
    try:
        st = os.stat(path)
        sig = [round(st.st_mtime), st.st_size]
    except OSError:
        return "none"
    hit = cache.get(path)
    if hit and hit[0] == sig:
        return hit[1]
    val = gemini_ocr.pdf_text_state(path)
    cache[path] = [sig, val]
    return val


# ── Routes ──────────────────────────────────────────────────────────
def register(app, login_required) -> None:
    mark_interrupted_on_startup()

    @app.route("/ocr")
    @login_required
    def ocr_page():
        return render_template("ocr.html", collections=search_engine.list_collections(),
                               gemini_ready=_gemini_ready(), choice=ocr_registry.get_choice(),
                               known=ocr_registry.count())

    @app.route("/api/ocr_pref", methods=["GET", "POST"])
    @login_required
    def api_ocr_pref():
        if request.method == "POST":
            c = ocr_registry.set_choice((request.get_json() or {}).get("choice", "ask"))
            log.info(f"OCR: duplicate choice set to '{c}' by {session['username']}")
            return jsonify({"success": True, "choice": c})
        return jsonify({"choice": ocr_registry.get_choice()})

    @app.route("/api/ocr_stage", methods=["POST"])
    @login_required
    def api_ocr_stage():
        username = session["username"]
        files = request.files.getlist("files")
        if not files:
            return jsonify({"success": False, "error": "Choose at least one file."}), 400
        _sweep()
        token = uuid.uuid4().hex[:12]
        stage_dir = os.path.join(TEMP_ROOT, f"ocr_{token}")
        os.makedirs(stage_dir, exist_ok=True)
        stage = {"token": token, "dir": stage_dir, "username": username, "created": time.time(), "files": {}}
        out, rejected = [], []
        t0 = time.time()
        for n, fs in enumerate(files, 1):
            orig = fs.filename or f"file_{n}"
            kind = gemini_ocr.kind_of(orig)
            if kind == "unsupported":
                rejected.append(orig)
                continue
            safe = ascii_filename(orig, "file")
            path = os.path.join(stage_dir, f"{n:03d}_{safe}")
            fs.save(path)
            sha = ocr_registry.sha256_file(path)
            dup = ocr_registry.lookup(sha)
            pages, text_state = None, ""
            if kind == "pdf":
                try:
                    import fitz
                    with fitz.open(path) as d:
                        pages = len(d)
                except Exception:
                    pages = None
                text_state = gemini_ocr.pdf_text_state(path)
            fid = f"f{n}"
            stage["files"][fid] = {"id": fid, "name": orig, "safe": safe, "path": path, "kind": kind, "sha": sha,
                                   "size": os.path.getsize(path), "pages": pages, "dup": dup}
            out.append({"id": fid, "name": orig, "kind": kind, "size": os.path.getsize(path), "pages": pages,
                        "text_state": text_state,
                        "duplicate": ({"when": dup.get("when"), "saved_as": dup.get("saved_as"),
                                       "destination": dup.get("destination"), "chars": dup.get("chars")}
                                      if dup else None)})
        if not out:
            _rmtree(stage_dir)
            return jsonify({"success": False, "error": "None of those files can be read. Use PDF, "
                            "JPG/PNG/WEBP, DOCX, TXT or MD."}), 400
        STAGES[token] = stage
        log.info(f"OCR [{username}]: staged {len(out)} file(s) in {time.time() - t0:.1f}s, "
                 f"{sum(1 for o in out if o['duplicate'])} already read by Gemini, rejected={rejected}")
        return jsonify({"success": True, "token": token, "files": out, "rejected": rejected,
                        "choice": ocr_registry.get_choice(), "gemini_ready": _gemini_ready()})

    @app.route("/api/ocr_run", methods=["POST"])
    @login_required
    def api_ocr_run():
        username = session["username"]
        data = request.get_json() or {}
        stage = STAGES.get(data.get("token", ""))
        if not stage or stage["username"] != username:
            return jsonify({"success": False, "error": "That upload expired. Choose the files again."}), 404
        if not _gemini_ready():
            return jsonify({"success": False, "error": "No Gemini key with a model is set up. Open Settings -> "
                            "Gemini API keys, add a key, load its models, pick one, save, then try again."}), 400
        busy = _busy_response()
        if busy:
            return busy
        collection = (data.get("collection") or "").strip()
        needs_col = any(f["kind"] in ("pdf", "doc") for f in stage["files"].values())
        if needs_col:
            if not collection or collection.lower() in ("credentials", "images"):
                return jsonify({"success": False, "error": "Pick a collection for the PDFs/documents."}), 400
            if collection not in search_engine.list_collections():
                created = search_engine.create_collection(collection)
                if not created.get("success"):
                    return jsonify({"success": False, "error": created.get("error", "Bad collection name.")}), 400
                collection = created["name"]
        decisions = {k: v for k, v in (data.get("decisions") or {}).items() if v in ("skip", "redo")}
        remember = data.get("remember")
        if remember in ("skip", "redo"):
            ocr_registry.set_choice(remember)
            log.info(f"OCR [{username}]: remembered duplicate choice '{remember}'")
        opts = _parse_options(data.get("options"))

        # Keep the uploaded files with the job (not in the temporary area) so Continue works later.
        files_dir = os.path.join(JOBS_DIR, uuid.uuid4().hex[:12], "files")
        os.makedirs(os.path.dirname(files_dir), exist_ok=True)
        shutil.move(stage["dir"], files_dir)
        STAGES.pop(stage["token"], None)
        items = []
        for fid, f in stage["files"].items():
            items.append({"id": fid, "name": f["name"], "safe": f["safe"], "kind": f["kind"], "sha": f["sha"],
                          "path": os.path.join(files_dir, os.path.basename(f["path"])), "size": f["size"],
                          "pages": f["pages"], "dup": f["dup"], "decision": decisions.get(fid),
                          "status": "pending", "message": ""})
        job = _new_job(username, "new", items, opts, collection, files_dir)
        _say(job, f"Started: {len(items)} file(s), mode={opts['mode']}, double-check={opts['verify']}, "
                  f"punctuation={opts['punctuation']}, smart text detection={opts['use_native_text']}, "
                  f"collection={collection or '-'}")
        _start(job)
        return jsonify({"success": True, "job_id": job["id"]})

    @app.route("/api/ocr_candidates")
    @login_required
    def api_ocr_candidates():
        return jsonify({"success": True, "items": _candidates()})

    @app.route("/api/ocr_reprocess", methods=["POST"])
    @login_required
    def api_ocr_reprocess():
        username = session["username"]
        data = request.get_json() or {}
        if not _gemini_ready():
            return jsonify({"success": False, "error": "No Gemini key with a model is set up (see Settings -> "
                            "Gemini API keys)."}), 400
        busy = _busy_response()
        if busy:
            return busy
        fresh = bool(data.get("start_over"))
        items = []
        for iid in data.get("items", []):
            parts = str(iid).split("|")
            if parts[0] == "pdf" and len(parts) == 3:
                col, fn = parts[1], parts[2]
                path = os.path.realpath(os.path.join(search_engine.COLLECTIONS_DIR, col, fn))
                root = os.path.realpath(search_engine.COLLECTIONS_DIR)
                if path.startswith(root + os.sep) and os.path.isfile(path) and fn.lower().endswith(".pdf"):
                    items.append({"id": iid, "kind": "pdf", "name": fn, "safe": fn, "collection": col, "path": path,
                                  "sha": ocr_registry.sha256_file(path), "fresh": fresh,
                                  "status": "pending", "message": ""})
            elif parts[0] == "img" and len(parts) == 2:
                fn = parts[1]
                path = os.path.realpath(os.path.join(images_module.IMAGES_DIR, fn))
                root = os.path.realpath(images_module.IMAGES_DIR)
                if path.startswith(root + os.sep) and os.path.isfile(path):
                    items.append({"id": iid, "kind": "image", "name": fn, "safe": fn, "collection": "images",
                                  "path": path, "sha": ocr_registry.sha256_file(path),
                                  "status": "pending", "message": ""})
        if not items:
            return jsonify({"success": False, "error": "Nothing valid was selected."}), 400
        opts = _parse_options(data.get("options"))
        job = _new_job(username, "reprocess", items, opts)
        _say(job, f"Reprocessing {len(items)} stored file(s) with Gemini: mode={opts['mode']}, "
                  f"double-check={opts['verify']}, punctuation={opts['punctuation']}. "
                  f"{'Starting over.' if fresh else 'PDFs that were stopped earlier continue from their last page.'}")
        _start(job)
        return jsonify({"success": True, "job_id": job["id"], "count": len(items)})

    @app.route("/api/ocr_status/<job_id>")
    @login_required
    def api_ocr_status(job_id):
        job = _get_job(job_id)
        if not job or job["username"] != session["username"]:
            return jsonify({"error": "Job not found."}), 404
        try:
            since = max(0, int(request.args.get("since", 0)))
        except ValueError:
            since = 0
        c = _counts(job)
        results = [{"name": it["name"], "status": it["status"], "message": it["message"]}
                   for it in job["items"] if it["status"] != "pending"]
        finished = job["state"] != "running"
        return jsonify({"stage": job.get("stage", job["state"]), "state": job["state"], "finished": finished,
                        "cancelled": job["state"] == "stopped", "pause_reason": job.get("pause_reason", ""),
                        "retry_at": _clock(job.get("retry_at")), "files_total": c["total"],
                        "files_done": c["total"] - c["remaining"], "remaining": c["remaining"],
                        "current": job.get("current", ""), "page": job.get("page"), "summary": job["summary"],
                        "results": results, "log": job["log"][since:], "next": len(job["log"]),
                        "indexing": job.get("indexing", False), "can_continue": finished and c["remaining"] > 0,
                        "elapsed": int(time.time() - job["started"])})

    @app.route("/api/ocr_cancel/<job_id>", methods=["POST"])
    @login_required
    def api_ocr_cancel(job_id):
        job = _get_job(job_id)
        if not job or job["username"] != session["username"]:
            return jsonify({"error": "Job not found."}), 404
        job["cancel"].set()
        _say(job, "Stop requested -- finishing the current request first.")
        return jsonify({"success": True})

    @app.route("/api/ocr_saved_jobs")
    @login_required
    def api_ocr_saved_jobs():
        out = []
        try:
            names = os.listdir(JOBS_DIR)
        except FileNotFoundError:
            names = []
        for fn in names:
            if not fn.endswith(".json"):
                continue
            job = _get_job(fn[:-5])
            if not job or job["username"] != session["username"]:
                continue
            c = _counts(job)
            if c["remaining"] == 0 or job["state"] == "running":
                continue
            nxt = next((it for it in job["items"] if it["status"] not in ("done", "skipped")), None)
            out.append({"id": job["id"], "kind": job["kind"], "state": job["state"],
                        "reason": job.get("pause_reason", ""), "retry_at": _clock(job.get("retry_at")),
                        "when": time.strftime("%Y-%m-%d %H:%M", time.localtime(job["created"])),
                        "done": c["done"] + c["skipped"], "total": c["total"], "remaining": c["remaining"],
                        "next_name": nxt["name"] if nxt else "", "summary": job["summary"]})
        out.sort(key=lambda j: j["when"], reverse=True)
        return jsonify({"success": True, "jobs": out})

    @app.route("/api/ocr_continue/<job_id>", methods=["POST"])
    @login_required
    def api_ocr_continue(job_id):
        job = _get_job(job_id)
        if not job or job["username"] != session["username"]:
            return jsonify({"success": False, "error": "That job is no longer saved."}), 404
        if not _gemini_ready():
            return jsonify({"success": False, "error": "No Gemini key with a model is set up "
                            "(Settings -> Gemini API keys)."}), 400
        busy = _busy_response()
        if busy:
            return busy
        if job["state"] == "running":
            return jsonify({"success": False, "error": "This job is already running."}), 409
        if job["kind"] == "new" and job.get("files_dir") and not os.path.isdir(job["files_dir"]):
            return jsonify({"success": False, "error": "The uploaded files of this job were removed, so it cannot "
                            "continue. Upload them again; finished pages are remembered."}), 410
        job["cancel"] = threading.Event()
        job["started"] = time.time()
        for it in job["items"]:
            if it["status"] == "failed":            # a failed file is tried again
                it["status"] = "pending"
        _say(job, "Continuing. Finished files and finished pages are not read again.")
        _start(job)
        return jsonify({"success": True, "job_id": job["id"]})

    @app.route("/api/ocr_discard/<job_id>", methods=["POST"])
    @login_required
    def api_ocr_discard(job_id):
        job = _get_job(job_id)
        if not job or job["username"] != session["username"]:
            return jsonify({"success": False, "error": "Job not found."}), 404
        if job["state"] == "running":
            return jsonify({"success": False, "error": "Stop the job first."}), 409
        for it in job["items"]:
            if it["status"] != "done" and it.get("sha"):
                gemini_ocr.clear_checkpoint(it["sha"])
        _cleanup_job_files(job)
        JOBS.pop(job_id, None)
        log.info(f"OCR job {job_id} was discarded by {session['username']}.")
        return jsonify({"success": True})
