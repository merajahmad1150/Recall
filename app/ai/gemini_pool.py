"""
gemini_pool.py -- several Gemini API keys (different Google accounts), each with its
own model, used one after another so a key that hits its limit never stops your work.

How it behaves
--------------
* Keys are tried in the order you list them ("one after another"), or round-robin
  ("spread evenly", faster because each key's per-minute limit is separate).
* When Google answers "quota exceeded" (HTTP 429) the key goes into a cool-down and the
  very same request is sent again with the NEXT key, with no waiting and no error shown.
  Google's own "retry in N seconds" is used; a DAILY limit rests that key until the daily
  reset (midnight Pacific time). Cool-downs survive a restart (gemini_pool_state.json),
  so Recall does not keep knocking on a key that is already used up.
* A short wait (up to ~100 s) when every key is cooling is simply waited out. A longer
  one raises AllKeysLimited, which the OCR jobs turn into a clean PAUSE you can continue
  later; chat shows a plain message instead.
* A key Google rejects as invalid is switched off (until you edit it) and skipped.
* Each key row is a separate "slot": the same key can be listed twice with two different
  models, because Google counts the free quota per model.

Nothing here prints keys. Settings never receives a full key back, only the last 4 characters.
"""

import os
import re
import json
import time
import uuid
import hashlib
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import requests as http

log = logging.getLogger("recall")

from utils import paths
BASE_DIR = paths.ROOT
STATE_FILE = paths.POOL_STATE_FILE
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
MAX_SLOTS = 8
SHORT_WAIT = 100.0          # seconds: a limit that ends sooner than this is just waited out

# Google sometimes refuses religious or poetic text as "recitation" or "harmful". For OCR of the
# user's OWN documents these filters only cause empty answers, so the adjustable ones are off.
SAFETY_OFF = [{"category": c, "threshold": "BLOCK_NONE"} for c in (
    "HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH",
    "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT")]


# ── Errors ──────────────────────────────────────────────────────────
class GeminiError(RuntimeError):
    pass


class GeminiQuotaError(GeminiError):
    def __init__(self, message, retry_after=None, daily=False, quota_ids=None):
        super().__init__(message)
        self.retry_after = retry_after
        self.daily = daily
        self.quota_ids = quota_ids or []


class GeminiKeyError(GeminiError):
    pass


class GeminiTransientError(GeminiError):
    pass


class GeminiCancelled(Exception):
    pass


class NoKeysConfigured(GeminiError):
    pass


class GeminiOfflineError(GeminiTransientError):
    """The computer cannot reach Google at all (no internet). Other keys would fail the same way."""


class AllKeysLimited(GeminiError):
    """Every usable key is cooling down for longer than the short-wait limit."""
    def __init__(self, retry_at: float, detail: str):
        super().__init__(f"All Gemini keys have reached their limit. {detail}")
        self.retry_at = retry_at
        self.detail = detail


# ── Reading Google's error text ─────────────────────────────────────
def _parse_error(resp) -> Tuple[str, Optional[float], bool, List[str]]:
    """(plain message, retry seconds, is_daily, quota ids)."""
    try:
        err = resp.json().get("error", {}) or {}
    except Exception:
        err = {}
    msg = (err.get("message") or resp.text or "")[:400].replace("\n", " ")
    retry, ids = None, []
    for d in err.get("details", []) or []:
        t = str(d.get("@type", ""))
        if t.endswith("RetryInfo"):
            m = re.match(r"([\d.]+)s", str(d.get("retryDelay", "")))
            if m:
                retry = float(m.group(1))
        if t.endswith("QuotaFailure"):
            for v in d.get("violations", []) or []:
                qid = v.get("quotaId") or v.get("quotaMetric") or ""
                if qid:
                    ids.append(str(qid))
    if retry is None:
        m = re.search(r"retry in ([\d.]+)\s*s", msg, re.IGNORECASE)
        if m:
            retry = float(m.group(1))
    daily = any("perday" in q.lower().replace("_", "").replace("-", "") for q in ids) \
        or "per day" in msg.lower() or (retry is not None and retry > 3600)
    return msg, retry, daily, ids


def post_once(model: str, body: dict, api_key: str, timeout: int = 120, label: str = "",
              transient_attempts: int = 3, cancel: Optional[threading.Event] = None) -> dict:
    """
    ONE key, ONE model. Busy servers (500/502/503/504) and network trouble are retried a few
    times with short waits. A quota error (429) or a bad key is raised immediately so the pool
    can switch keys instead of waiting.
    """
    url = f"{GEMINI_BASE_URL}/models/{model}:generateContent"
    delay, last = 4.0, ""
    for attempt in range(1, transient_attempts + 1):
        if cancel is not None and cancel.is_set():
            raise GeminiCancelled()
        t0 = time.time()
        try:
            resp = http.post(url, params={"key": api_key}, json=body, timeout=timeout)
        except (http.exceptions.Timeout, http.exceptions.ConnectionError) as e:
            last = f"{type(e).__name__}"
            log.warning(f"Gemini {label} attempt {attempt}/{transient_attempts}: network problem "
                        f"after {time.time() - t0:.0f}s ({last})")
            if isinstance(e, http.exceptions.ConnectionError) and not isinstance(e, http.exceptions.Timeout) \
                    and time.time() - t0 < 5:
                raise GeminiOfflineError("No internet connection: Google cannot be reached from this computer.")
        else:
            code = resp.status_code
            if code == 200:
                log.debug(f"Gemini {label} ok in {time.time() - t0:.1f}s")
                return resp.json()
            msg, retry, daily, ids = _parse_error(resp)
            if code == 429:
                raise GeminiQuotaError(msg, retry, daily, ids)
            if code in (400, 401, 403) and re.search(r"api key|API_KEY|permission|not valid|denied", msg, re.I):
                raise GeminiKeyError(msg)
            if code not in (500, 502, 503, 504):
                raise GeminiError(f"Gemini HTTP {code}: {msg}")
            last = f"HTTP {code}"
            log.warning(f"Gemini {label} attempt {attempt}/{transient_attempts}: {code} "
                        f"{'server busy' if code == 503 else 'server error'}")
        if attempt < transient_attempts:
            end = time.time() + delay
            while time.time() < end:
                if cancel is not None and cancel.is_set():
                    raise GeminiCancelled()
                time.sleep(0.5)
            delay = min(delay * 2, 30.0)
    raise GeminiTransientError(f"Gemini did not answer after {transient_attempts} tries ({last}).")


def extract_text(data: dict) -> Tuple[str, Optional[str], Optional[str]]:
    """(text, finishReason, blockReason). Empty text is a normal, explainable outcome."""
    block = (data.get("promptFeedback") or {}).get("blockReason")
    cands = data.get("candidates") or []
    if not cands:
        return "", None, block
    cand = cands[0]
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    return text.strip(), cand.get("finishReason"), block


# ── Configuration (config.json -> "gemini_keys") ────────────────────
def _config() -> Dict:
    from ai import chat_engine
    return chat_engine.load_config()


def _write_config(cfg: Dict) -> None:
    from ai import chat_engine
    tmp = chat_engine.CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, chat_engine.CONFIG_FILE)


def _auto_id(key: str, model: str) -> str:
    return "k" + hashlib.sha1(f"{key}|{model}".encode()).hexdigest()[:8]


def all_slots() -> List[Dict]:
    """
    The slots in use, in order. Your listed keys come first. Keys set up the OLD way (the single
    "Gemini for OCR" box, and the main chat provider when it is Gemini) are added behind them
    as last-resort slots unless the same key is already listed, so nothing already working breaks.
    """
    cfg = _config()
    block = cfg.get("gemini_keys") or {}
    slots: List[Dict] = []
    seen = set()
    for s in block.get("slots", []) or []:
        key = (s.get("api_key") or "").strip()
        if not key:
            continue
        slot = {"id": s.get("id") or _auto_id(key, s.get("model", "")), "label": s.get("label") or "Key",
                "api_key": key, "model": (s.get("model") or "").strip(), "enabled": bool(s.get("enabled", True)),
                "use_ocr": bool(s.get("use_ocr", True)), "use_chat": bool(s.get("use_chat", True)),
                "source": "listed"}
        slots.append(slot)
        seen.add(key)
    legacy = cfg.get("gemini_ocr", {}) or {}
    if legacy.get("api_key") and legacy["api_key"] not in seen:
        slots.append({"id": _auto_id(legacy["api_key"], legacy.get("model", "")), "label": "Earlier OCR key",
                      "api_key": legacy["api_key"], "model": legacy.get("model", ""), "enabled": True,
                      "use_ocr": True, "use_chat": False, "source": "legacy"})
        seen.add(legacy["api_key"])
    for i, k in enumerate([x.strip() for x in os.environ.get("GEMINI_API_KEYS", "").split(",") if x.strip()], 1):
        if k not in seen:                                 # keys from the optional .env file
            slots.append({"id": _auto_id(k, os.environ.get("GEMINI_MODEL", "")), "label": f".env key {i}", "api_key": k,
                          "model": os.environ.get("GEMINI_MODEL", "gemini-2.5-flash-lite"), "enabled": True,
                          "use_ocr": True, "use_chat": True, "source": "env"})
            seen.add(k)
    ai = cfg.get("ai", {}) or {}
    if ai.get("provider") == "gemini" and ai.get("api_key") and ai["api_key"] not in seen:
        slots.append({"id": _auto_id(ai["api_key"], ai.get("model", "")), "label": "Main chat key",
                      "api_key": ai["api_key"], "model": ai.get("model", ""), "enabled": True,
                      "use_ocr": True, "use_chat": True, "source": "main"})
    return slots


def rotation_mode() -> str:
    m = ((_config().get("gemini_keys") or {}).get("rotation") or "sequential")
    return m if m in ("sequential", "spread") else "sequential"


def _usable(slot: Dict, kind: str) -> bool:
    return bool(slot["enabled"] and slot["api_key"] and slot["model"]
                and (slot["use_ocr"] if kind == "ocr" else slot["use_chat"]))


def has_slots(kind: str = "ocr") -> bool:
    return any(_usable(s, kind) for s in all_slots())


def primary_slot(kind: str = "ocr") -> Optional[Dict]:
    for s in all_slots():
        if _usable(s, kind):
            return s
    return None


# ── Cool-down state ─────────────────────────────────────────────────
_lock = threading.RLock()
_rr = {"ocr": 0, "chat": 0}


def _load_state() -> Dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_state(state: Dict) -> None:
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=1)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        log.warning(f"Could not save the Gemini key state: {e}")


def _st(state: Dict, sid: str) -> Dict:
    return state.setdefault(sid, {"cooldown_until": 0, "reason": "", "daily": False, "invalid": "",
                                  "ok": 0, "limited": 0, "streak": 0, "last_ok": 0})


def next_daily_reset(now: Optional[float] = None) -> float:
    """Free-tier daily quotas reset at midnight Pacific time."""
    now = now or time.time()
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Los_Angeles")
        dt = datetime.fromtimestamp(now, tz)
        nxt = (dt + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
        return nxt.timestamp()
    except Exception:                       # no tz database on this PC: assume PST (UTC-8)
        dt = datetime.fromtimestamp(now, timezone.utc)
        nxt = dt.replace(hour=8, minute=1, second=0, microsecond=0)
        if nxt <= dt:
            nxt += timedelta(days=1)
        return nxt.timestamp()


def _fmt_clock(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")


def _mark_limited(slot: Dict, err: GeminiQuotaError) -> float:
    with _lock:
        state = _load_state()
        st = _st(state, slot["id"])
        now = time.time()
        st["streak"] = st.get("streak", 0) + 1
        st["limited"] = st.get("limited", 0) + 1
        if err.daily:
            until, why = next_daily_reset(now), "daily limit"
        elif err.retry_after is not None:
            until, why = now + err.retry_after + 2, "per-minute limit"
        else:                               # Google gave no hint: back off 1 min, 5 min, 30 min, then daily
            steps = [60, 300, 1800]
            until = now + steps[st["streak"] - 1] if st["streak"] <= len(steps) else next_daily_reset(now)
            why = "limit"
        # A key that keeps hitting its limit again right after resting (for example a model whose
        # free limit is 0) is rested longer each time, so it is never hammered.
        if st["streak"] >= 5:
            until, why = max(until, next_daily_reset(now)), "repeated limit"
        elif st["streak"] >= 3:
            until, why = max(until, now + 600), "repeated limit"
        st.update(cooldown_until=until, reason=why, daily=bool(err.daily))
        _save_state(state)
    log.warning(f"Gemini key '{slot['label']}' ({slot['model']}) hit its {why}"
                f"{' [' + ', '.join(err.quota_ids)[:80] + ']' if err.quota_ids else ''}; "
                f"resting until {_fmt_clock(until)}.")
    return until


def _mark_ok(slot: Dict) -> None:
    with _lock:
        state = _load_state()
        st = _st(state, slot["id"])
        was = st.get("cooldown_until", 0)
        st.update(ok=st.get("ok", 0) + 1, streak=0, last_ok=time.time(), cooldown_until=0, reason="", daily=False)
        if st["ok"] % 25 == 1 or was:       # do not rewrite the file on every single call
            _save_state(state)


def _mark_invalid(slot: Dict, err: Exception) -> None:
    with _lock:
        state = _load_state()
        _st(state, slot["id"])["invalid"] = str(err)[:200]
        _save_state(state)
    log.error(f"Gemini key '{slot['label']}' was rejected by Google and is switched off until you edit it: {err}")


def _cooldown(state: Dict, slot: Dict) -> float:
    st = state.get(slot["id"]) or {}
    if st.get("invalid"):
        return float("inf")
    return float(st.get("cooldown_until", 0) or 0)


def clear_cooldowns() -> None:
    with _lock:
        state = _load_state()
        for st in state.values():
            st.update(cooldown_until=0, reason="", daily=False, streak=0)
        _save_state(state)
    log.info("Gemini key cool-downs were cleared by the user.")


def _sleep(seconds: float, cancel: Optional[threading.Event]) -> None:
    end = time.time() + seconds
    while time.time() < end:
        if cancel is not None and cancel.is_set():
            raise GeminiCancelled()
        time.sleep(min(0.5, max(0.0, end - time.time())))


# ── The main entry point ────────────────────────────────────────────
def generate(body: dict, kind: str = "ocr", label: str = "", timeout: int = 120,
             cancel: Optional[threading.Event] = None, transient_attempts: int = 3,
             spread: bool = False, exclude_first: int = 0) -> dict:
    """
    Sends `body` to Gemini using the first key that can take it; on a limit, switches to the next.
    kind = "ocr" (vision, punctuation, translation) or "chat". Raises NoKeysConfigured,
    AllKeysLimited, GeminiCancelled, GeminiError.
    """
    skipped_transient: set = set()
    last_transient: Optional[Exception] = None
    announced_wait = False
    wait_cycles = 0
    while True:
        slots = [s for s in all_slots() if _usable(s, kind)]
        if exclude_first:                  # background work never touches the first key(s): they are for chat
            slots = slots[exclude_first:]
        if not slots:
            raise NoKeysConfigured("No Gemini key with a model is set up for this task. Open Settings -> "
                                   "Gemini API keys, add a key, press 'Load models', pick one and save.")
        state = _load_state()
        now = time.time()
        avail = [s for s in slots if _cooldown(state, s) <= now and s["id"] not in skipped_transient]
        if not avail:
            if last_transient is not None and all(s["id"] in skipped_transient or _cooldown(state, s) > now
                                                  for s in slots):
                raise GeminiError(str(last_transient))
            resting = [_cooldown(state, s) for s in slots if now < _cooldown(state, s) < float("inf")]
            if not resting:
                bad = "; ".join(f"'{s['label']}': {(state.get(s['id']) or {}).get('invalid', '')}" for s in slots)
                raise GeminiError(f"Every Gemini key was rejected by Google ({bad}). Fix them in Settings.")
            soonest = min(resting)
            wait = soonest - now
            if wait <= SHORT_WAIT and wait_cycles < 3:
                wait_cycles += 1
                if not announced_wait:
                    log.info(f"All Gemini keys are resting; the shortest rest ends in {wait:.0f}s -- waiting.")
                    announced_wait = True
                _sleep(wait + 0.5, cancel)
                continue
            raise AllKeysLimited(soonest, f"The first key is available again around {_fmt_clock(soonest)}. "
                                          f"Add another key in Settings -> Gemini API keys to keep going now.")
        if (spread or rotation_mode() == "spread") and len(avail) > 1:
            with _lock:
                _rr[kind] = (_rr[kind] + 1) % len(avail)
                slot = avail[_rr[kind]]
        else:
            slot = avail[0]
        try:
            data = post_once(slot["model"], body, slot["api_key"], timeout=timeout,
                             label=f"{label or kind} [{slot['label']}]", cancel=cancel,
                             transient_attempts=transient_attempts)
        except GeminiQuotaError as e:
            until = _mark_limited(slot, e)
            nxt = [s for s in slots if s["id"] != slot["id"] and _cooldown(_load_state(), s) <= time.time()]
            if nxt:
                log.info(f"Switching from Gemini key '{slot['label']}' to '{nxt[0]['label']}' "
                         f"(the first rests until {_fmt_clock(until)}).")
            continue
        except GeminiKeyError as e:
            _mark_invalid(slot, e)
            continue
        except GeminiOfflineError:
            raise                              # no internet: trying the other keys would fail the same way
        except GeminiTransientError as e:
            skipped_transient.add(slot["id"])
            last_transient = e
            if len([s for s in slots if s["id"] not in skipped_transient]) == 0:
                raise
            log.warning(f"Gemini key '{slot['label']}' is not answering (server busy); trying the next key.")
            continue
        _mark_ok(slot)
        return data


# ── Helpers for the Settings page ───────────────────────────────────
def _mask(key: str) -> str:
    return ("\u2022" * 8 + key[-4:]) if len(key) >= 8 else "\u2022" * len(key)


def snapshot() -> Dict:
    """Everything the Settings card needs. Never contains a full key."""
    state = _load_state()
    now = time.time()
    rows = []
    for s in all_slots():
        st = state.get(s["id"]) or {}
        cd = _cooldown(state, s)
        status = "ready"
        if st.get("invalid"):
            status = "rejected"
        elif now < cd:
            status = "resting"
        elif not s["enabled"]:
            status = "off"
        rows.append({"id": s["id"], "label": s["label"], "key_hint": _mask(s["api_key"]), "model": s["model"],
                     "enabled": s["enabled"], "use_ocr": s["use_ocr"], "use_chat": s["use_chat"],
                     "source": s["source"], "status": status,
                     "rest_until": _fmt_clock(cd) if status == "resting" else "",
                     "rest_reason": st.get("reason", "") if status == "resting" else "",
                     "error": st.get("invalid", ""), "ok_calls": st.get("ok", 0), "limit_hits": st.get("limited", 0)})
    return {"rotation": rotation_mode(), "slots": rows, "max_slots": MAX_SLOTS}


def save_from_ui(rotation: str, rows: List[Dict]) -> Dict:
    """
    Rows come from the Settings card. A row without a typed key keeps its stored key (matched by
    id). Changing a row's key or model clears its cool-down/rejection.
    """
    cfg = _config()
    old = {s["id"]: s for s in all_slots()}
    new_slots, errors = [], []
    for i, r in enumerate(rows[:MAX_SLOTS], 1):
        sid = (r.get("id") or "").strip()
        typed = (r.get("api_key") or "").strip()
        prev = old.get(sid)
        key = typed or (prev["api_key"] if prev else "")
        if not key:
            continue
        model = (r.get("model") or "").strip()
        if not model:
            errors.append(f"Row {i}: pick a model (press 'Load models' first).")
        new_id = sid if (prev and key == prev["api_key"] and model == prev["model"]) else \
            "k" + uuid.uuid4().hex[:8]
        new_slots.append({"id": new_id, "label": (r.get("label") or f"Key {i}").strip()[:40],
                          "api_key": key, "model": model, "enabled": bool(r.get("enabled", True)),
                          "use_ocr": bool(r.get("use_ocr", True)), "use_chat": bool(r.get("use_chat", True))})
    cfg["gemini_keys"] = {"rotation": rotation if rotation in ("sequential", "spread") else "sequential",
                          "slots": new_slots}
    _write_config(cfg)
    with _lock:                              # forget state of slots that no longer exist
        state = _load_state()
        keep = {s["id"] for s in new_slots}
        _save_state({k: v for k, v in state.items() if k in keep})
    log.info(f"Gemini keys saved: {len(new_slots)} key row(s), rotation={cfg['gemini_keys']['rotation']}.")
    return {"success": True, "saved": len(new_slots), "warnings": errors}


def models_for(slot_id: str = "", api_key: str = "") -> Dict:
    from ai import chat_engine
    key = api_key.strip()
    if not key and slot_id:
        for s in all_slots():
            if s["id"] == slot_id:
                key = s["api_key"]
    if not key:
        return {"success": False, "error": "Enter the key first."}
    return chat_engine.fetch_available_models("gemini", key)


def test_slot(slot_id: str = "", api_key: str = "", model: str = "") -> Dict:
    key = api_key.strip()
    if not key and slot_id:
        for s in all_slots():
            if s["id"] == slot_id:
                key, model = s["api_key"], model or s["model"]
    if not key or not model:
        return {"success": False, "error": "A key and a model are needed to test."}
    body = {"contents": [{"role": "user", "parts": [{"text": "Reply with the single word: OK"}]}],
            "generationConfig": {"maxOutputTokens": 16, "temperature": 0}}
    t0 = time.time()
    try:
        data = post_once(model, body, key, timeout=30, label="test", transient_attempts=1)
        text, _, _ = extract_text(data)
        return {"success": True, "message": f"Works ({time.time() - t0:.1f}s). Answer: {text[:30] or '(empty)'}"}
    except GeminiQuotaError as e:
        when = "today's limit is used up" if e.daily else "its per-minute limit is reached right now"
        return {"success": False, "error": f"The key is valid, but {when}. {str(e)[:120]}"}
    except GeminiKeyError as e:
        return {"success": False, "error": f"Google rejected this key: {str(e)[:150]}"}
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
