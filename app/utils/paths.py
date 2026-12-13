"""
paths.py -- the ONE place that knows where everything lives.

Project layout (everything under D:\\Tools\\Recall):

    Recall.bat  Setup.bat  README.md  CHANGELOG.md  requirements.txt
    app\\        all Python code, plus app\\templates (the web pages)
    data\\       everything Recall stores: collections, OCR text, Roman copies,
                originals backup, chat database, config, caches
    logs\\       recall.log (+ dated files)
    models\\     downloaded AI models (kept on D:)
    tools\\      optional helpers
    venv\\       the Python environment made by Setup.bat

Old layouts (code and data files lying loose in the project root) are moved into
this layout automatically, once, by migrate_legacy_layout(). Nothing is deleted:
old code goes to  _old_layout_backup\\ .
"""
import os
import re
import shutil
import time

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))     # ...\\app
ROOT = os.environ.get("RECALL_ROOT") or os.path.dirname(APP_DIR)

try:                                                  # optional .env next to Recall.bat (never committed)
    from utils import envfile as _envfile
    _envfile.load(os.path.join(ROOT, ".env"))
except Exception:
    pass
DATA = os.path.join(ROOT, "data")
LOG_DIR = os.path.join(ROOT, "logs")
MODELS_DIR = os.path.join(ROOT, "models")
TEMPLATES_DIR = os.path.join(APP_DIR, "ui", "templates")

COLLECTIONS_DIR = os.path.join(DATA, "collections")
OCR_STORE_DIR = os.path.join(DATA, "ocr_store")          # Gemini page text of scanned PDFs
OCR_WORK_DIR = os.path.join(DATA, "ocr_work")            # checkpoints + saved jobs
TEXT_CACHE_DIR = os.path.join(DATA, "text_cache")        # extracted PDF text (old + new)
EMBED_DIR = os.path.join(DATA, "embeddings")             # semantic vectors (numpy)
EMBED_LEGACY_DIR = os.path.join(DATA, "embed_cache")     # old JSON vectors, converted once
ROMAN_DIR = os.path.join(DATA, "roman_store")            # Roman Urdu copies (separate files)
BACKUP_DIR = os.path.join(DATA, "urdu_backup")           # verbatim ORIGINAL text, never edited
RECOVERED_DIR = os.path.join(DATA, "recovered")          # old text brought back
VERSIONS_DIR = os.path.join(DATA, "versions")            # every overwritten text is kept here
TEMP_DIR = os.path.join(DATA, "temp")
CATALOG_DB = os.path.join(DATA, "library.db")            # catalog + full-text index
CHAT_DB = os.path.join(DATA, "recall_data.db")
CONFIG_FILE = os.path.join(DATA, "config.json")
ACCOUNTS_FILE = os.path.join(DATA, "accounts.json")
MEMORY_FILE = os.path.join(DATA, "memory.json")
OCR_REGISTRY_FILE = os.path.join(DATA, "ocr_registry.json")
POOL_STATE_FILE = os.path.join(DATA, "gemini_pool_state.json")
LAUNCH_CHOICE_FILE = os.path.join(DATA, "launch_choice.json")
ABOUT_FILE = os.path.join(DATA, "about_recall.txt")

# loose files / folders that used to live in the project root -> new home
_LEGACY_DATA = {
    "collections": COLLECTIONS_DIR, "ocr_store": OCR_STORE_DIR, "_ocr_work": OCR_WORK_DIR,
    "_text_cache": TEXT_CACHE_DIR, "_embed_cache": EMBED_LEGACY_DIR, "_temp_media": TEMP_DIR,
    "recall_data.db": CHAT_DB, "config.json": CONFIG_FILE, "accounts.json": ACCOUNTS_FILE,
    "memory.json": MEMORY_FILE, "ocr_registry.json": OCR_REGISTRY_FILE,
    "gemini_pool_state.json": POOL_STATE_FILE, "launch_choice.json": LAUNCH_CHOICE_FILE,
    "about_recall.txt": ABOUT_FILE,
}
# old code / deployment leftovers: moved aside (never deleted)
_LEGACY_JUNK = [
    "accounts.py", "app.py", "chat_engine.py", "chats.py", "gemini_ocr.py", "gemini_pool.py",
    "images.py", "media_ingest.py", "memory.py", "ocr_jobs.py", "ocr_registry.py", "ocr_sidecar.py",
    "precise_extract.py", "reranker.py", "search.py", "semantic_search.py", "smart_ocr.py",
    "sysinfo.py", "util_names.py", "vault.py", "whatsapp_import.py", "templates", "media_ingest",
    "__pycache__", "Dockerfile", "docker-compose.yml", "docker-entrypoint.sh", ".dockerignore",
    "COOLIFY_DEPLOY.md", "setup_wsl_coolify.ps1", "UPGRADE_NOTES.md", "start_tunnel.bat",
]


_LEGACY_RE = re.compile(r"^.*?[\\/](collections|_ocr_work|_temp_media|ocr_store|_text_cache)[\\/](.*)$", re.I)
_LEGACY_MAP = {"collections": "collections", "_ocr_work": "ocr_work", "_temp_media": "temp",
               "ocr_store": "ocr_store", "_text_cache": "text_cache"}


def translate_legacy(path: str) -> str:
    """A path remembered by an older version (e.g. D:\\Tools\\Recall\\collections\\poetry\\x.pdf) ->
    where that file lives now (data\\collections\\poetry\\x.pdf). Other paths are returned unchanged."""
    if not path or path.startswith(DATA):
        return path
    m = _LEGACY_RE.match(path)
    if not m:
        return path
    rest = [x for x in re.split(r"[\\/]", m.group(2)) if x]
    return os.path.join(DATA, _LEGACY_MAP[m.group(1).lower()], *rest)


_OLD_FLAT_MODULES = (
    "accounts catalog chat_engine chats drive_import file_ingest gemini_ocr gemini_pool images import_jobs import_routes "
    "keyword_search learning ledger lexicon library_chat library_routes media_ingest memory ocr_jobs ocr_registry "
    "ocr_sidecar paths precise_extract progress recovery reranker research roman_store search semantic_search smart_ocr "
    "smart_paste sysinfo textnorm util_names vault web_import whatsapp_import busy"
).split()


def ensure_dirs():
    for d in (DATA, LOG_DIR, MODELS_DIR, COLLECTIONS_DIR, OCR_STORE_DIR, OCR_WORK_DIR, TEXT_CACHE_DIR,
              EMBED_DIR, ROMAN_DIR, BACKUP_DIR, RECOVERED_DIR, VERSIONS_DIR, TEMP_DIR):
        os.makedirs(d, exist_ok=True)


def _merge_move(src: str, dst: str, conflicts_dir: str, moved: list, log) -> None:
    """Moves src to dst. If dst already exists (e.g. Setup.bat created empty folders there first), the two
    are MERGED: everything that is not at dst yet is moved over; a file that exists in both places stays
    where it is in dst and the old copy is kept in _old_layout_backup\\conflicts (never lost)."""
    if not os.path.exists(dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
        return
    if os.path.isdir(src) and os.path.isdir(dst):
        for name in os.listdir(src):
            _merge_move(os.path.join(src, name), os.path.join(dst, name),
                        os.path.join(conflicts_dir, name), moved, log)
        try:
            os.rmdir(src)                                   # only succeeds when it is now empty
        except OSError:
            pass
        return
    # a file that exists on both sides: keep the old one safe
    os.makedirs(conflicts_dir if os.path.isdir(src) else os.path.dirname(conflicts_dir), exist_ok=True)
    try:
        shutil.move(src, conflicts_dir)
        moved.append(f"{os.path.basename(src)} (already existed) -> _old_layout_backup\\conflicts")
    except Exception as e:
        log(f"LAYOUT  could not set aside duplicate {src}: {e}")


def migrate_legacy_layout(log=print):
    """Moves old loose root files into data\\ / _old_layout_backup\\. Safe to run on every start.
    Folders are merged, so a data\\collections that already exists (even with a few files in it) never
    stops the real collections from being moved in."""
    moved = []
    os.makedirs(DATA, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    conflicts = os.path.join(ROOT, "_old_layout_backup", "conflicts_" + stamp)
    for old, new in _LEGACY_DATA.items():
        src = os.path.join(ROOT, old)
        if os.path.exists(src):
            try:
                before = os.path.exists(new)
                _merge_move(src, new, os.path.join(conflicts, old), moved, log)
                moved.append(f"{old} -> data\\{os.path.relpath(new, DATA)}" + (" (merged)" if before else ""))
            except Exception as e:                         # a locked file must never stop start-up
                log(f"LAYOUT  could not move {old}: {e}")
    backup = os.path.join(ROOT, "_old_layout_backup", time.strftime("%Y%m%d_%H%M%S"))
    for name in _LEGACY_JUNK:
        src = os.path.join(ROOT, name)
        if os.path.exists(src) and os.path.abspath(src) != APP_DIR:
            try:
                os.makedirs(backup, exist_ok=True)
                shutil.move(src, os.path.join(backup, name))
                moved.append(f"{name} -> _old_layout_backup")
            except Exception as e:
                log(f"LAYOUT  could not move {name}: {e}")
    # folders the old setup created in the root that are now empty
    for name in ("poetry", "hadith"):
        pass
    # code files of the old FLAT app\\ layout (v1.12-v1.14) are moved aside; the new code lives in packages
    flat = os.path.join(APP_DIR)
    old_flat = [m + ".py" for m in _OLD_FLAT_MODULES] + ["app.py"]
    stale = [n for n in old_flat if os.path.isfile(os.path.join(flat, n))]
    if stale:
        dest = os.path.join(ROOT, "_old_layout_backup", "app_flat_" + time.strftime("%Y%m%d_%H%M%S"))
        os.makedirs(dest, exist_ok=True)
        for n in stale:
            try:
                shutil.move(os.path.join(flat, n), os.path.join(dest, n))
            except Exception as e:
                log(f"LAYOUT  could not move old module {n}: {e}")
        if os.path.isdir(os.path.join(flat, "templates")):
            try:
                shutil.move(os.path.join(flat, "templates"), os.path.join(dest, "templates"))
            except Exception as e:
                log(f"LAYOUT  could not move old templates: {e}")
        moved.append(f"{len(stale)} old module(s) of the flat app\\ layout -> _old_layout_backup")
    ensure_dirs()
    return moved
