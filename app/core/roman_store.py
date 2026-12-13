"""
roman_store.py -- Roman copies of Urdu / Arabic / Hindi text, and the verbatim ORIGINAL backup.

Rules (as requested)
  * Nothing is ever deleted or edited in place. The original extracted text is copied, byte for byte, to
        data\\urdu_backup\\<collection>\\<file>.orig.txt
    and that file is what Recall returns when someone asks for the ORIGINAL poetry / text.
  * Every Urdu / Arabic / Hindi document also gets a SEPARATE Roman copy:
        data\\roman_store\\<collection>\\<file>.roman.txt      (same number of lines as the original)
    Made instantly by rules (status 'rule'), then improved in the background with Gemini in small
    chunks (status 'gemini') when a Gemini key is set. Roman text is what the fuzzy search likes best.
  * New Urdu content added later is picked up automatically (the catalog calls queue_if_needed()).
"""
import os
import re
import time
import json
import shutil
import logging
import threading
from typing import List, Optional

from utils import paths
from core import textnorm

log = logging.getLogger("recall")
_lock = threading.RLock()
_wake = threading.Event()
_worker_started = False
_state = {"running": False, "current": "", "done_docs": 0, "chunks_done": 0, "paused_until": 0.0, "message": "",
          "run_requested": False, "fails_in_row": 0}
STATUS_FILE = os.path.join(paths.ROMAN_DIR, "_status.json")
CHUNK_CHARS = 3200
CHUNK_LINES = 70
THROTTLE_SECONDS = 4.0
SETTINGS_FILE = os.path.join(paths.ROMAN_DIR, "_settings.json")
MAX_FAILS_IN_ROW = 4
FAIL_WAIT = 15.0
IDLE_BEFORE_WORK = 20.0


def _safe(name: str) -> str:
    return name.replace("/", "_").replace("\\", "_")


def _backup_path(col: str, fname: str) -> str:
    return os.path.join(paths.BACKUP_DIR, _safe(col), _safe(fname) + ".orig.txt")


def _roman_path(col: str, fname: str) -> str:
    return os.path.join(paths.ROMAN_DIR, _safe(col), _safe(fname) + ".roman.txt")


def _meta_path(col: str, fname: str) -> str:
    return _roman_path(col, fname)[:-4] + ".json"


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def keep_version(col: str, fname: str, old_text: str, why: str) -> Optional[str]:
    """Any text that is about to be replaced is first kept here. Returns the file written."""
    if not (old_text or "").strip():
        return None
    d = os.path.join(paths.VERSIONS_DIR, _safe(col), _safe(fname))
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, time.strftime("%Y%m%d_%H%M%S") + f"_{why}.txt")
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(old_text)
    return p


def ensure_backup(col: str, fname: str, text: str, script: str) -> None:
    """Verbatim original of every non-Latin document. If the extraction changed later, the previous
    original moves to versions\\ (never lost) and the backup holds the newest extraction."""
    if script not in ("urdu", "arabic", "hindi", "mixed") or not (text or "").strip():
        return
    bp = _backup_path(col, fname)
    with _lock:
        if os.path.exists(bp):
            try:
                with open(bp, "r", encoding="utf-8", newline="") as f:
                    old = f.read()
            except Exception:
                old = None
            if old == text:
                return
            if old is not None:
                keep_version(col, fname, old, "previous_original")
                log.info(f"ROMAN original of '{fname}' changed: previous original kept in versions")
        _write(bp, text)


def original_text(col: str, fname: str) -> Optional[str]:
    try:
        with open(_backup_path(col, fname), "r", encoding="utf-8", newline="") as f:
            return f.read()
    except Exception:
        return None


def lines_for(col: str, fname: str) -> Optional[List[str]]:
    try:
        with open(_roman_path(col, fname), "r", encoding="utf-8", newline="") as f:
            return f.read().split("\n")
    except Exception:
        return None


def roman_text(col: str, fname: str) -> Optional[str]:
    ls = lines_for(col, fname)
    return "\n".join(ls) if ls is not None else None


def _meta(col: str, fname: str) -> dict:
    try:
        with open(_meta_path(col, fname), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _write_meta(col: str, fname: str, **kw) -> None:
    m = _meta(col, fname)
    m.update(kw)
    m["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _write(_meta_path(col, fname), json.dumps(m, ensure_ascii=False, indent=1))


def queue_if_needed(col: str, fname: str, script: str) -> None:
    """Makes the instant rule-based Roman copy and wakes the Gemini improver."""
    from core import catalog
    if script not in ("urdu", "arabic", "hindi", "mixed"):
        return
    with _lock:
        orig = original_text(col, fname)
        if orig is None:
            return
        cur = lines_for(col, fname)
        meta = _meta(col, fname)
        olines = orig.split("\n")
        if cur is not None and len(cur) == len(olines) and meta.get("orig_len") == len(orig):
            return                                       # up to date
        # the original changed (or no copy yet): rebuild the instant version
        rl = [textnorm.to_roman(x) for x in olines]
        _write(_roman_path(col, fname), "\n".join(rl))
        _write_meta(col, fname, engine="rule", orig_len=len(orig), lines=len(olines), gemini_chunks_done=0)
    catalog.set_roman_status(col, fname, "rule")
    catalog.refresh_roman(col, fname)
    if get_settings()["auto"]:
        _wake.set()


# ── Gemini improvement (small chunks, resumable) ─────────────────────
_PROMPT = (
    "Transliterate (do NOT translate) each numbered line below into Roman letters (Latin script) the way a "
    "native Urdu speaker writes Roman Urdu: e.g. 'دل' -> 'dil', 'محبت' -> 'mohabbat'. Hindi (Devanagari) "
    "and Arabic text are written the same Roman way. Keep numbers, punctuation and English words as they are. "
    "Answer with EXACTLY one output line per input line, in the same format 'NUMBER<TAB>roman text', using the "
    "same numbers. Output nothing else.\n\nLINES:\n"
)
_SYS = "You are a careful transliteration tool for Urdu, Hindi and Arabic. You never translate or add comments."
_NUM_LINE = re.compile(r"^\s*(\d+)\s*[\t|:.)\-]+\s?(.*)$")


def _chunks(lines: List[str]):
    """Groups of non-empty lines (index, text). Blank lines are never sent: models drop or merge them, which
    used to break the line count and throw whole chunks away."""
    cur, size = [], 0
    for i, ln in enumerate(lines):
        if not ln.strip():
            continue
        cur.append((i, ln))
        size += len(ln) + 6
        if size >= CHUNK_CHARS or len(cur) >= CHUNK_LINES:
            yield cur
            cur, size = [], 0
    if cur:
        yield cur


def _convert_chunk(chunk: List[tuple]) -> dict:
    """{line index: roman text} for the lines Gemini answered correctly; any line it missed or garbled
    is simply left out and keeps its rule-based Roman text (one bad line no longer costs the whole chunk)."""
    from ai import chat_engine
    body = "\n".join(f"{n}\t{t.strip()}" for n, (_i, t) in enumerate(chunk, 1))
    _count_request()
    out = chat_engine.call_gemini_text_task(_PROMPT + body, _SYS, raise_on_limit=True, background=True)
    if not out or out.startswith("\u26a0"):
        return {}
    out = re.sub(r"^```\w*\n|\n```$", "", out.strip())
    got = {}
    for ln in out.split("\n"):
        m = _NUM_LINE.match(ln)
        if m:
            n = int(m.group(1))
            if 1 <= n <= len(chunk) and m.group(2).strip():
                got[n] = m.group(2).strip()
    res = {}
    for n, (idx, text) in enumerate(chunk, 1):
        if n in got:
            res[idx] = got[n]
    if len(res) < len(chunk):
        log.debug(f"ROMAN Gemini answered {len(res)} of {len(chunk)} lines; the rest keep the rule-based version")
    return res


# ── Settings + daily budget (Gemini is only used within the limits YOU set) ──
_DEFAULTS = {"auto": False, "daily_budget": 60, "used_date": "", "used": 0}


def get_settings() -> dict:
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = {}
    s = dict(_DEFAULTS, **d)
    if s["used_date"] != time.strftime("%Y-%m-%d"):
        s["used_date"], s["used"] = time.strftime("%Y-%m-%d"), 0
    return s


def _save_settings(s: dict) -> None:
    _write(SETTINGS_FILE, json.dumps(s, indent=1))


def set_settings(auto=None, daily_budget=None) -> dict:
    with _lock:
        s = get_settings()
        if auto is not None:
            s["auto"] = bool(auto)
        if daily_budget is not None:
            s["daily_budget"] = max(0, min(2000, int(daily_budget)))
            _state["paused_until"] = 0.0                         # a new budget lifts the "until tomorrow" pause
        _save_settings(s)
    if (s["auto"], s["daily_budget"]) != _state.get("last_logged_settings"):
        _state["last_logged_settings"] = (s["auto"], s["daily_budget"])
        log.info(f"ROMAN settings: automatic={s['auto']}, daily request budget={s['daily_budget']}")
    return s


def _count_request() -> None:
    with _lock:
        s = get_settings()
        s["used"] += 1
        _save_settings(s)


def budget_left() -> int:
    s = get_settings()
    return max(0, s["daily_budget"] - s["used"])


def _budget_stop() -> None:
    """The budget is used up: tell it ONCE per day (the old version repeated this line every 5 minutes because
    the finished Start request stayed switched on), clear the request and sleep until the new day."""
    _state["run_requested"] = False
    today = time.strftime("%Y-%m-%d")
    if _state.get("budget_notice") != today:
        _state["budget_notice"] = today
        log.info("ROMAN daily budget reached; stopped. It can be started again tomorrow or with a higher budget.")
    tomorrow = time.mktime(time.strptime(today, "%Y-%m-%d")) + 86400 + 60
    _state["paused_until"] = tomorrow


def _usable_background_keys() -> int:
    """Keys the Roman work may use: all except the first (reserved for chat)."""
    try:
        from ai import gemini_pool
        from ai import chat_engine
        if not chat_engine.load_config().get("roman_use_gemini", True):
            return 0
        n = len([s for s in gemini_pool.all_slots() if gemini_pool._usable(s, "ocr")])
        return max(0, n - 1)
    except Exception:
        return 0


def _gemini_ready() -> bool:
    return _usable_background_keys() > 0


def _improve_doc(col: str, fname: str) -> str:
    """Returns 'done', 'stop' (limit / budget / failures: stop the whole run) or 'next'."""
    from core import catalog
    from ai import gemini_pool
    from utils import busy
    orig = original_text(col, fname)
    cur = lines_for(col, fname)
    if orig is None or cur is None:
        return "done"
    meta = _meta(col, fname)
    if meta.get("engine") == "gemini" and meta.get("complete"):
        return "done"
    olines = orig.split("\n")
    done = set(meta.get("done_chunks", []))
    catalog.set_roman_status(col, fname, "pending")
    chunks = list(_chunks(olines))
    for chunk in chunks:
        key = chunk[0][0]
        if key in done:
            continue
        # stop conditions are checked BEFORE every request
        if not (_state["run_requested"] or get_settings()["auto"]):
            _state["message"] = "Stopped."
            return "stop"
        if budget_left() <= 0:
            _state["message"] = "Today's request budget is used up; it continues tomorrow (or raise the budget)."
            _budget_stop()
            return "stop"
        if _usable_background_keys() == 0:
            _state["message"] = "No spare Gemini key (the first key is kept for chat). Add another key."
            return "stop"
        while not busy.idle_for(IDLE_BEFORE_WORK):              # questions always come first
            time.sleep(2.0)
            if not (_state["run_requested"] or get_settings()["auto"]):
                return "stop"
        try:
            conv = _convert_chunk(chunk)
        except (gemini_pool.AllKeysLimited, gemini_pool.NoKeysConfigured, gemini_pool.GeminiOfflineError) as e:
            _state["paused_until"] = time.time() + 1800
            _state["message"] = f"The spare Gemini keys are at their limit; paused ({e})"
            log.info(f"ROMAN paused: {e}")
            return "stop"
        except Exception as e:
            conv = None
            _state["fails_in_row"] += 1
            log.warning(f"ROMAN chunk of '{fname}' failed ({_state['fails_in_row']} in a row): {type(e).__name__}: {e}")
            if _state["fails_in_row"] >= MAX_FAILS_IN_ROW:
                _state["paused_until"] = time.time() + 1800
                _state["run_requested"] = False
                _state["message"] = ("Google keeps answering 'server busy'; stopped for 30 minutes so the keys are not "
                                     "wasted. Press Start later.")
                log.warning("ROMAN stopped after repeated failures (circuit breaker, 30 min)")
                return "stop"
            time.sleep(FAIL_WAIT)
            continue                     # a FAILED chunk is NOT marked done: it is retried on the next run
        _state["fails_in_row"] = 0
        for idx, txt in conv.items():
            cur[idx] = txt
        done.add(key)
        _state["chunks_done"] += 1
        with _lock:
            _write(_roman_path(col, fname), "\n".join(cur))
            _write_meta(col, fname, engine="gemini", done_chunks=sorted(done), orig_len=len(orig),
                        lines=len(olines), complete=False, total_chunks=len(chunks))
        time.sleep(THROTTLE_SECONDS)
    if all(ch[0][0] in done for ch in chunks):
        with _lock:
            _write_meta(col, fname, engine="gemini", done_chunks=sorted(done), complete=True, orig_len=len(orig),
                        lines=len(olines), total_chunks=len(chunks))
        catalog.set_roman_status(col, fname, "gemini")
        catalog.refresh_roman(col, fname)
        log.info(f"ROMAN '{fname}' ({col}): Roman copy improved with Gemini ({len(olines)} lines)")
        return "done"
    return "next"


def audit_legacy() -> int:
    """v1.12.1 marked a document 'done' even when some chunks had FAILED (Google 503) and kept the rule-based text
    for them. A chunk whose lines are all still identical to the rule-based version was never improved: it is
    put back on the to-do list (the improved chunks are kept). Returns how many documents were re-opened."""
    from core import catalog
    fixed = 0
    for d in catalog.list_docs():
        col, fn = d["collection"], d["filename"]
        meta = _meta(col, fn)
        if meta.get("engine") != "gemini" or "done_chunks" in meta:
            continue
        orig, cur = original_text(col, fn), lines_for(col, fn)
        if orig is None or cur is None:
            continue
        ol = orig.split("\n")
        if len(cur) != len(ol):
            continue
        done, total = [], 0
        for chunk in _chunks(ol):
            total += 1
            same = sum(1 for i, t in chunk if cur[i].strip() == textnorm.to_roman(t).strip())
            if same < 0.9 * len(chunk):
                done.append(chunk[0][0])
        with _lock:
            _write_meta(col, fn, engine="gemini", done_chunks=done, complete=(len(done) == total), orig_len=len(orig),
                        lines=len(ol), total_chunks=total, audited=True)
        if len(done) < total:
            catalog.set_roman_status(col, fn, "rule")
            fixed += 1
            log.info(f"ROMAN audit: '{fn}' has {total - len(done)} of {total} chunk(s) that were never improved; "
                     f"they are back on the to-do list")
    return fixed


def _is_tiny(group) -> bool:
    o = original_text(*group[0])
    return o is not None and len(o.strip()) <= 1500 and len([x for x in o.split("\n") if x.strip()]) <= 25


def _improve_tiny(batch) -> str:
    """Many small documents (the 3,500 image texts) go into ONE request instead of one request each.
    Returns 'ok' or 'stop'."""
    from core import catalog
    from ai import gemini_pool
    from utils import busy
    if not batch:
        return "ok"
    if not (_state["run_requested"] or get_settings()["auto"]):
        return "stop"
    if budget_left() <= 0:
        _state["message"] = "Today's request budget is used up; it continues tomorrow (or raise the budget)."
        _budget_stop()
        return "stop"
    if _usable_background_keys() == 0:
        _state["message"] = "No spare Gemini key (the first key is kept for chat). Add another key."
        return "stop"
    while not busy.idle_for(IDLE_BEFORE_WORK):
        time.sleep(2.0)
        if not (_state["run_requested"] or get_settings()["auto"]):
            return "stop"
    items = []                                   # (group, line index, text)
    for g in batch:
        for i, t in enumerate(original_text(*g[0]).split("\n")):
            if t.strip():
                items.append((g, i, t))
    chunk = [(n, t) for n, (_g, _i, t) in enumerate(items)]
    try:
        conv = _convert_chunk(chunk)
    except (gemini_pool.AllKeysLimited, gemini_pool.NoKeysConfigured, gemini_pool.GeminiOfflineError) as e:
        _state["paused_until"] = time.time() + 1800
        _state["message"] = f"The spare Gemini keys are at their limit; paused ({e})"
        log.info(f"ROMAN paused: {e}")
        return "stop"
    except Exception as e:
        _state["fails_in_row"] += 1
        log.warning(f"ROMAN batch of {len(batch)} small document(s) failed ({_state['fails_in_row']} in a row): "
                    f"{type(e).__name__}: {e}")
        if _state["fails_in_row"] >= MAX_FAILS_IN_ROW:
            _state["paused_until"] = time.time() + 1800
            _state["run_requested"] = False
            _state["message"] = "Repeated failures (network or 'server busy'); stopped for 30 minutes."
            log.warning("ROMAN stopped after repeated failures (circuit breaker, 30 min)")
            return "stop"
        time.sleep(FAIL_WAIT)
        return "ok"
    _state["fails_in_row"] = 0
    # distribute the answers back to their documents
    by_doc: dict = {}
    for n, (g, i, t) in enumerate(items):
        by_doc.setdefault(id(g), {"g": g, "lines": [], "got": 0})
        by_doc[id(g)]["lines"].append((i, n in conv))
    cur_cache: dict = {}
    for n, (g, i, t) in enumerate(items):
        key = g[0]
        if key not in cur_cache:
            cur_cache[key] = lines_for(*key) or original_text(*key).split("\n")
        if n in conv:
            cur_cache[key][i] = conv[n]
    for d in by_doc.values():
        g = d["g"]
        key = g[0]
        ok = sum(1 for _i, got in d["lines"] if got)
        with _lock:
            _write(_roman_path(*key), "\n".join(cur_cache[key]))
            complete = ok >= 0.8 * max(1, len(d["lines"]))
            _write_meta(*key, engine="gemini", complete=complete, done_chunks=[0] if complete else [],
                        orig_len=len(original_text(*key)), lines=len(cur_cache[key]), batched=True)
        if complete:
            catalog.set_roman_status(*key, "gemini")
            catalog.refresh_roman(*key)
            for dup in g[1:]:
                _clone(key, dup)
            _state["done_docs"] += 1
    _state["chunks_done"] += 1
    log.info(f"ROMAN batch: {len(batch)} small document(s) improved with ONE request")
    time.sleep(THROTTLE_SECONDS)
    return "ok"


def _clone(src: tuple, dst: tuple) -> bool:
    """The same text stored twice (a PDF and its restored .txt) is converted ONCE; the copy is reused."""
    from core import catalog
    try:
        so, do = original_text(*src), original_text(*dst)
        sl = lines_for(*src)
        if so is None or do is None or sl is None or len(so.split("\n")) != len(do.split("\n")):
            return False
        with _lock:
            _write(_roman_path(*dst), "\n".join(sl))
            m = _meta(*src)
            _write_meta(*dst, engine=m.get("engine", "gemini"), done_chunks=m.get("done_chunks", []), complete=True,
                        orig_len=len(do), lines=len(do.split("\n")), cloned_from=f"{src[0]}/{src[1]}")
        catalog.set_roman_status(*dst, "gemini")
        catalog.refresh_roman(*dst)
        log.info(f"ROMAN '{dst[1]}' ({dst[0]}) has the same text as '{src[1]}': Roman copy reused, no Gemini call needed")
        return True
    except Exception as e:
        log.warning(f"ROMAN clone failed: {e}")
        return False


def _pending_groups():
    """Pending documents grouped by identical text; the first of each group is converted, the rest copy it."""
    from core import catalog
    groups: dict = {}
    for d in catalog.list_docs():
        if d["roman_status"] not in ("rule", "pending"):
            continue
        rec = catalog.doc_record(d["collection"], d["filename"]) or {}
        groups.setdefault(rec.get("text_hash") or f"{d['collection']}/{d['filename']}", []).append((d["collection"], d["filename"]))
    ordered = sorted(groups.values(), key=lambda g: (g[0][0] == "images", g[0][0].lower(), g[0][1].lower()))
    return ordered


def _worker():
    while True:
        _wake.wait(timeout=300)
        _wake.clear()
        try:
            if time.time() < _state["paused_until"]:
                continue
            if not (_state["run_requested"] or get_settings()["auto"]):
                continue                                       # nothing starts by itself unless you allow it
            if budget_left() <= 0:
                _budget_stop()
                continue
            if not _gemini_ready():
                _state["message"] = "No spare Gemini key available (the first key is reserved for chat)."
                _state["run_requested"] = False
                continue
            _state["running"], _state["message"], _state["fails_in_row"] = True, "", 0
            log.info(f"ROMAN run started (budget left today: {budget_left()} request(s))")
            tiny, tiny_chars, stopped = [], 0, False
            for group in _pending_groups():
                rep = group[0]
                _state["current"] = rep[1]
                if _is_tiny(group):
                    tiny.append(group)
                    tiny_chars += len(original_text(*rep) or "")
                    if tiny_chars >= 3000 or len(tiny) >= 40:
                        if _improve_tiny(tiny) == "stop":
                            stopped = True
                            break
                        tiny, tiny_chars = [], 0
                    continue
                res = _improve_doc(*rep)
                if res == "stop":
                    stopped = True
                    break
                if res == "done":
                    for dup in group[1:]:
                        _clone(rep, dup)
                    _state["done_docs"] += 1
            if not stopped and tiny:
                stopped = _improve_tiny(tiny) == "stop"
            if not stopped:
                _state["message"] = "All documents are done."
                log.info("ROMAN run finished: nothing left to improve")
                _state["run_requested"] = False
        except Exception as e:
            log.error(f"ROMAN worker error: {type(e).__name__}: {e}", exc_info=True)
        finally:
            _state.update(running=False, current="")


def start_worker():
    """Starts the (idle) worker thread. It does NOTHING until you press Start or switch 'automatic' on."""
    global _worker_started
    if _worker_started:
        return
    _worker_started = True
    threading.Thread(target=_worker, name="roman-worker", daemon=True).start()
    if get_settings()["auto"]:
        _wake.set()


def status() -> dict:
    from core import catalog
    c = catalog.conn()
    rows = c.execute("SELECT roman_status, COUNT(*) n FROM docs GROUP BY roman_status").fetchall()
    st = {r["roman_status"]: r["n"] for r in rows}
    s = get_settings()
    return dict(_state, counts=st, gemini_ready=_gemini_ready(), auto=s["auto"], daily_budget=s["daily_budget"],
                used_today=s["used"], budget_left=budget_left())


def start_run():
    start_worker()
    if budget_left() <= 0:
        _state["message"] = "Today's request budget is used up. Raise the daily budget to continue now."
        return
    _state["paused_until"] = 0.0
    _state["run_requested"] = True
    _state["fails_in_row"] = 0
    _wake.set()


def stop_run():
    _state["run_requested"] = False
    set_settings(auto=False)


def kick():                      # kept for older callers
    start_run()
