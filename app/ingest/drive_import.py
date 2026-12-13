"""
drive_import.py -- a Google Drive folder (or file) link, or a folder on this computer, into the Recall library.

Everything in the folder is saved: PDFs, text, Word / Excel / PowerPoint (their text is extracted), images,
audio and video (kept; transcribed with Whisper if you ask), and any other file (kept as an original).
Sub-folders are included. The source is never changed.

Google limit: a shared-link folder page lists at most 50 items per folder level. For bigger folders use
"Import a folder from this computer" on a copy synced by Google Drive for desktop (no limit).
"""
import os
import re
import shutil
import logging

from utils import paths
from ingest import import_jobs
from ingest import file_ingest

log = logging.getLogger("recall")


def is_drive_link(url: str) -> bool:
    return bool(re.search(r"drive\.google\.com|docs\.google\.com", url or ""))


def _file_id(url: str):
    m = re.search(r"/d/([a-zA-Z0-9_-]{10,})", url) or re.search(r"[?&]id=([a-zA-Z0-9_-]{10,})", url)
    return m.group(1) if m else None


def _download_folder(url: str, work: str, job) -> int:
    """gdown's download_folder() differs between versions (remaining_ok / resume / use_cookies are not in every
    release). Only the options the INSTALLED version knows are passed. If gdown still fails, the folder is read
    from Google's 'embedded folder view' page and every file is downloaded one by one."""
    import gdown
    import inspect
    fn = gdown.download_folder
    params = set(inspect.signature(fn).parameters)
    kwargs = {"url": url, "output": work}
    for k, v in (("quiet", True), ("use_cookies", False), ("remaining_ok", True), ("resume", True)):
        if k in params:
            kwargs[k] = v
    job.say(f"gdown {getattr(gdown, '__version__', '?')}: options used = {sorted(kwargs)}")
    try:
        got = fn(**kwargs)
        n = len(got or [])
        if n:
            return n
        job.say("gdown returned no files; trying the other method", "warning")
    except Exception as e:
        job.say(f"gdown could not read the folder ({type(e).__name__}: {str(e)[:200]}); trying the other method", "warning")
    return _download_folder_manual(url, work, job)


_FILE_ID = re.compile(r"[-\w]{25,}")


def parse_embedded_folder(html: str):
    """Items of Google's embedded folder page: [(id, name, is_folder)]."""
    items = []
    for m in re.finditer(r'<div class="flip-entry"[^>]*id="entry-([-\w]+)"(.*?)(?=<div class="flip-entry"|</body>|$)', html, re.S):
        fid, block = m.group(1), m.group(2)
        t = re.search(r'class="flip-entry-title"[^>]*>(.*?)</div>', block, re.S)
        name = re.sub(r"<[^>]+>", "", t.group(1)).strip() if t else fid
        import html as _h
        name = _h.unescape(name)
        is_folder = "/drive/folders/" in block or "folders/" + fid in block
        items.append((fid, name, is_folder))
    return items


def _download_folder_manual(url: str, work: str, job, depth: int = 0) -> int:
    import requests
    import gdown
    m = re.search(r"/folders/([-\w]+)", url)
    if not m:
        raise RuntimeError("Could not read the folder id from that link.")
    fid = m.group(1)
    r = requests.get(f"https://drive.google.com/embeddedfolderview?id={fid}", timeout=40,
                     headers={"User-Agent": "Mozilla/5.0"})
    if r.status_code != 200:
        raise RuntimeError(f"Google refused the folder view (HTTP {r.status_code}). Is it shared as 'Anyone with the link'?")
    items = parse_embedded_folder(r.text)
    job.say(f"folder view lists {len(items)} item(s)" + (f" (sub-folder level {depth})" if depth else ""))
    count = 0
    for iid, name, is_folder in items:
        job.check_cancel()
        if is_folder:
            sub = os.path.join(work, re.sub(r'[\\/:*?"<>|]+', "_", name)[:80])
            os.makedirs(sub, exist_ok=True)
            if depth < 6:
                count += _download_folder_manual(f"https://drive.google.com/drive/folders/{iid}", sub, job, depth + 1)
            continue
        try:
            out = gdown.download(id=iid, output=os.path.join(work, re.sub(r'[\\/:*?"<>|]+', "_", name)[:120]), quiet=True)
            if out:
                count += 1
            else:
                job.say(f"could not download {name}", "warning")
        except Exception as e:
            job.say(f"could not download {name}: {type(e).__name__}: {str(e)[:120]}", "warning")
    return count


def run_drive(job: import_jobs.Job) -> None:
    url = job.params["url"].strip()
    collection = job.params.get("collection") or "Google Drive"
    transcribe = bool(job.params.get("transcribe", False))
    language = job.params.get("language") or None
    if not is_drive_link(url):
        raise RuntimeError("That does not look like a Google Drive link.")
    try:
        import gdown  # noqa: F401
    except ImportError:
        raise RuntimeError("gdown is not installed (Setup.bat installs it).")
    work = os.path.join(paths.TEMP_DIR, "drive_" + job.id)
    os.makedirs(work, exist_ok=True)
    try:
        if "/folders/" in url:
            job.say("downloading the folder (it must be shared as 'Anyone with the link') ...")
            n = _download_folder(url, work, job)
            job.say(f"{n} file(s) downloaded")
            if n >= 50:
                job.say("Google may list only 50 items per folder level through this link. If files are missing, import "
                        "the sub-folders separately, or use 'Folder on this PC' with a Google Drive for desktop copy.", "warning")
            if not n:
                raise RuntimeError("Nothing could be downloaded. Is the folder shared with 'Anyone with the link'?")
        else:
            import gdown
            fid = _file_id(url)
            if not fid:
                raise RuntimeError("Could not read a file id from that link.")
            job.say("downloading the file ...")
            out = gdown.download(id=fid, output=work + os.sep, quiet=True)
            if not out:
                raise RuntimeError("Download failed: the file may be private or removed.")
        job.check_cancel()
        file_ingest.ingest_tree(work, collection, job, source_label=f"Google Drive ({url})",
                                transcribe=transcribe, language=language)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    c = job.counters
    job.summary = (f"saved to collection '{collection}': {c.get('text', 0)} text, {c.get('pdf', 0)} PDF, "
                   f"{c.get('image', 0)} image, {c.get('media', 0)} audio/video, {c.get('other', 0)} other; "
                   f"{c.get('failed', 0)} failed.")
    job.say(job.summary)


def run_local(job: import_jobs.Job) -> None:
    folder = job.params["path"].strip().strip('"')
    collection = job.params.get("collection") or os.path.basename(folder.rstrip("\\/")) or "Imported folder"
    if not os.path.isdir(folder):
        raise RuntimeError(f"Folder not found: {folder}")
    file_ingest.ingest_tree(folder, collection, job, source_label=f"folder {os.path.basename(folder)}",
                            transcribe=bool(job.params.get("transcribe", False)),
                            language=job.params.get("language") or None)
    c = job.counters
    job.summary = (f"saved to collection '{collection}': {c.get('text', 0)} text, {c.get('pdf', 0)} PDF, "
                   f"{c.get('image', 0)} image, {c.get('media', 0)} audio/video, {c.get('other', 0)} other; "
                   f"{c.get('failed', 0)} failed.")
    job.say(job.summary)
