"""
ui/server.py -- Recall: the web application (Flask) and the start-up code.
Started by app/run.py (Recall.bat).
"""

import os, sys, json, hashlib, re, socket, io, zipfile, time, threading, uuid
from datetime import datetime
from functools import wraps
from flask import (Flask, render_template, request, redirect,
                   url_for, session, jsonify, Response, send_file, abort)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))      # ...\\app
from utils import paths
_LAYOUT_MOVES = paths.migrate_legacy_layout()      # one-time tidy-up of an old, messy folder layout
from core import search as search_engine
from utils import busy
from utils import progress
from core import learning
from core import keyword_search
from core import research
from core import catalog
from core import roman_store
from core import recovery
from ui import library_routes
from ui import import_routes
from core import ledger
from core import semantic_search
from core import vault  as credential_vault
from core import memory as mem_module
from ai import chat_engine
from ui import chats as chat_store
from ingest import media_ingest
from ingest import images as images_module
from core import precise_extract
from ui import accounts
from ingest import whatsapp_import
from ai import gemini_pool
from ocr import ocr_jobs
from ocr import ocr_registry
from utils import sysinfo
from utils.util_names import ascii_filename

BASE_DIR    = paths.ROOT
CONFIG_FILE = paths.CONFIG_FILE

# ── Logging: one file per day in D:\Tools\Recall\logs\, plus console ──
# Switching to waitress (for the long-uptime fix) silently lost the
# per-request activity log Flask's OWN dev server used to print
# automatically -- waitress doesn't do that by default. This restores
# visibility on purpose: logins, logouts, every chat question and its
# outcome, and errors, for every account -- written to both the
# console AND a dated file on disk, so a session's full history is
# still there to review (or send over) even after the terminal window
# is long gone.
import logging
from logging.handlers import TimedRotatingFileHandler

LOG_DIR = paths.LOG_DIR
os.makedirs(LOG_DIR, exist_ok=True)

class WaitressTriggerNoiseFilter(logging.Filter):
    """
    Squelches a known Windows-only waitress bug: its inter-thread
    wake-up mechanism (a loopback socket pair used to interrupt its
    select() loop) occasionally races with a connection being torn
    down -- typically triggered by a burst of short-lived requests
    (frequent status polling, or a Tailscale/tunnel connection
    dropping and reconnecting) -- and then logs "OSError: [WinError
    10038] An operation was attempted on something that is not a
    socket" once per request on that channel until it's cleaned up.
    It's cosmetic noise, not a crash (other connections keep working),
    but left unfiltered it can flood the console/log with dozens of
    identical tracebacks in a row. This lets one through per minute as
    a quiet reminder it's happening, and drops the rest -- a genuinely
    different waitress error always still gets through untouched.
    """
    def __init__(self):
        super().__init__()
        self._last_seen = 0.0
        self._suppressed_since_last = 0

    def filter(self, record):
        msg = record.getMessage()
        if "WinError 10038" not in msg and "not a socket" not in msg:
            return True
        now = time.time()
        if now - self._last_seen > 60:
            if self._suppressed_since_last:
                record.msg = (f"(harmless Windows waitress connection-reset bug -- "
                               f"{self._suppressed_since_last} more suppressed in the last minute) "
                               + str(record.msg))
            self._last_seen = now
            self._suppressed_since_last = 0
            return True
        self._suppressed_since_last += 1
        return False

recall_logger = logging.getLogger("recall")
recall_logger.setLevel(logging.DEBUG)   # everything is recorded -- nothing hidden
recall_logger.propagate = False
if not recall_logger.handlers:  # avoid duplicate handlers if this module ever gets reloaded
    _fmt = logging.Formatter("[%(asctime)s] %(levelname)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    _file_handler = TimedRotatingFileHandler(
        os.path.join(LOG_DIR, "recall.log"), when="midnight", backupCount=60, encoding="utf-8")
    _file_handler.suffix = "%Y-%m-%d"
    _file_handler.setLevel(logging.DEBUG)
    _file_handler.setFormatter(_fmt)
    recall_logger.addHandler(_file_handler)

    class _QuietConsoleHandler(logging.StreamHandler):
        """
        The black window shows what matters and does not repeat itself: INFO and above, and when the
        same kind of message (numbers ignored) keeps coming, the first two are shown and the rest are
        counted into one "(repeated N more times)" line. The LOG FILE still gets every line at DEBUG
        level. Set RECALL_CONSOLE_LEVEL=DEBUG to see everything here too.
        """
        WINDOW = 900.0                           # 15 minutes

        def __init__(self):
            super().__init__()
            self._seen = {}                      # key -> [shown, window_start, suppressed]

        def _flush_expired(self, now):
            for key, st in list(self._seen.items()):
                if now - st[1] > self.WINDOW:
                    if st[2] > 0:
                        self._write_line(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] INFO: "
                                         f"... the line \"{key[:70]}\" repeated {st[2]} more time(s) "
                                         f"(all are in the log file)")
                    del self._seen[key]

        def _write_line(self, text):
            try:
                self.stream.write(text + self.terminator)
                self.flush()
            except Exception:
                pass

        def emit(self, record):
            try:
                if record.levelno < logging.WARNING:
                    key = re.sub(r"\d+(\.\d+)?", "#", record.getMessage())[:90]
                    now = time.time()
                    self._flush_expired(now)
                    st = self._seen.setdefault(key, [0, now, 0])
                    st[0] += 1
                    if st[0] > 2:
                        st[2] += 1
                        return
                super().emit(record)
            except Exception:
                self.handleError(record)

    _console_handler = _QuietConsoleHandler()
    _console_handler.setLevel(getattr(logging, os.environ.get("RECALL_CONSOLE_LEVEL", "INFO").upper(), logging.INFO))
    _console_handler.setFormatter(_fmt)
    recall_logger.addHandler(_console_handler)

    # waitress's own request-queue-depth warnings and channel errors go
    # through Python's standard "waitress" logger -- route those into
    # the same file+console (with the noise filter applied), and
    # CRITICALLY stop them from also propagating up to the root logger,
    # which is what was causing every waitress error to print TWICE:
    # once here (nicely formatted), and once more as raw unformatted
    # text via a default handler some library installs on the root
    # logger. That second, uncontrolled copy is what flooded the console.
    _waitress_logger = logging.getLogger("waitress")
    _waitress_logger.addHandler(_file_handler)
    _waitress_logger.addHandler(_console_handler)
    _waitress_logger.addFilter(WaitressTriggerNoiseFilter())
    _waitress_logger.setLevel(logging.INFO)
    _waitress_logger.propagate = False

app = Flask(__name__)

# ── Full-detail logging hooks ──────────────────────────────────────
# Every request (who, what, how long, which status) and every unhandled error -- with its
# complete traceback -- goes to the log, so a crash always explains itself afterwards.
import traceback as _traceback
from werkzeug.exceptions import HTTPException as _HTTPException

_poll_stats = {"n": 0, "t": time.time()}

@app.before_request
def _log_request_start():
    request._t0 = time.time()

@app.after_request
def _log_request_end(resp):
    try:
        ms = (time.time() - getattr(request, "_t0", time.time())) * 1000
        path = request.path
        if path.startswith("/static"):
            return resp
        polling = resp.status_code == 200 and request.method == "GET" and (
            "_status/" in path or path.startswith("/stream_logs") or path.startswith("/api/ocr_saved_jobs")
            or path.startswith("/api/gemini_keys"))
        if polling:                                   # the page asks for progress every second or two
            _poll_stats["n"] += 1
            if time.time() - _poll_stats["t"] > 300:
                recall_logger.debug(f"HTTP progress polling: {_poll_stats['n']} request(s) in the last 5 minutes (not listed)")
                _poll_stats.update(n=0, t=time.time())
        else:
            recall_logger.debug(f"HTTP {request.method} {path} -> {resp.status_code} "
                                f"({ms:.0f} ms) user={session.get('username', '-')} ip={client_ip()}")
    except Exception:
        pass
    return resp

@app.errorhandler(Exception)
def _log_unhandled(e):
    if isinstance(e, _HTTPException):
        if e.code and e.code >= 500:
            recall_logger.error(f"HTTP error {e.code} on {request.method} {request.path}: {e}")
        return e
    recall_logger.error(f"UNHANDLED ERROR on {request.method} {request.path}: {type(e).__name__}: {e}\n"
                        + _traceback.format_exc())
    if request.path.startswith("/api/"):
        return jsonify({"success": False, "error": f"Server error: {type(e).__name__}: {e} (details are in the log)"}), 500
    return ("<h3>Something went wrong</h3><p>The full details were written to the log file in the "
            "logs folder. Please send that file.</p>", 500)

def _install_crash_hooks():
    def _main_hook(exc_type, exc, tb):
        recall_logger.critical("UNCAUGHT EXCEPTION (program stopping):\n"
                               + "".join(_traceback.format_exception(exc_type, exc, tb)))
        sys.__excepthook__(exc_type, exc, tb)
    sys.excepthook = _main_hook
    def _thread_hook(args):
        recall_logger.critical(f"UNCAUGHT EXCEPTION in thread '{args.thread.name if args.thread else '?'}':\n"
                               + "".join(_traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)))
    threading.excepthook = _thread_hook
_install_crash_hooks()

# ── Chat message formatting -- safe line-based markdown ────────────
from markupsafe import Markup, escape as _escape

def _format_chat_content(text):
    """
    Renders headings (#/##/###), bullet/numbered lists, blockquotes
    (for poems/quotes/passages -- styled as a distinct highlighted
    callout in chat.css), fenced code blocks (```), and inline
    **bold**/*italic*/***bold italic***/`code`. Every piece of actual
    text content passes through markupsafe's escape() before any HTML
    is added around it, so this is XSS-safe the same way the previous
    bold/italic/code-only version was.
    """
    if text is None:
        return Markup("")
    lines = str(text).split("\n")
    html_parts = []
    list_state = [None]   # "ul" | "ol" | None -- mutable cell so nested closures can update it
    bq_open = [False]
    in_code_fence = [False]

    def close_list():
        if list_state[0]:
            html_parts.append(f"</{list_state[0]}>")
            list_state[0] = None

    def close_blockquote():
        if bq_open[0]:
            html_parts.append("</blockquote>")
            bq_open[0] = False

    def inline(s):
        s = str(_escape(s))
        s = re.sub(r"\*\*\*(.+?)\*\*\*", r"<strong><em>\1</em></strong>", s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<em>\1</em>", s)
        s = re.sub(r"`([^`]+?)`", r"<code>\1</code>", s)
        return s

    for line in lines:
        stripped = line.strip()

        fence_m = re.match(r"^```(\w*)\s*$", stripped)
        if fence_m:
            if not in_code_fence[0]:
                close_list(); close_blockquote()
                html_parts.append("<pre><code>")
                in_code_fence[0] = True
            else:
                html_parts.append("</code></pre>")
                in_code_fence[0] = False
            continue
        if in_code_fence[0]:
            html_parts.append(str(_escape(line)) + "\n")
            continue

        heading_m = re.match(r"^(#{1,3})\s+(.*)$", stripped)
        if heading_m:
            close_list(); close_blockquote()
            tag = f"h{len(heading_m.group(1)) + 2}"  # #->h3, ##->h4, ###->h5 (fits inside a chat bubble)
            html_parts.append(f"<{tag} class='bubble-heading'>{inline(heading_m.group(2))}</{tag}>")
            continue

        bq_m = re.match(r"^>\s?(.*)$", stripped)
        if bq_m:
            close_list()
            if not bq_open[0]:
                html_parts.append("<blockquote>")
                bq_open[0] = True
            html_parts.append(inline(bq_m.group(1)) + "<br>")
            continue
        close_blockquote()

        ul_m = re.match(r"^[\-\*]\s+(.*)$", stripped)
        ol_m = re.match(r"^(\d+)[\.\)]\s+(.*)$", stripped)
        if ul_m:
            if list_state[0] != "ul":
                close_list(); html_parts.append("<ul>"); list_state[0] = "ul"
            html_parts.append(f"<li>{inline(ul_m.group(1))}</li>")
            continue
        elif ol_m:
            if list_state[0] != "ol":
                # start="N": keep the real number, so a list interrupted by a quote
                # block does not restart at 1 (every quote used to show as "1.").
                close_list(); html_parts.append(f'<ol start="{int(ol_m.group(1))}">'); list_state[0] = "ol"
            html_parts.append(f"<li>{inline(ol_m.group(2))}</li>")
            continue
        close_list()

        # A lone line of just "---"/"***"/"___" is a markdown horizontal
        # rule / decorative separator -- drop it rather than showing the
        # literal punctuation, which is exactly the visual noise this is
        # meant to clean up.
        if re.match(r"^([\-\*_])\1{2,}$", stripped):
            continue

        html_parts.append("<br>" if stripped == "" else inline(line) + "<br>")

    if in_code_fence[0]:
        html_parts.append("</code></pre>")

    close_list(); close_blockquote()
    return Markup("".join(html_parts))

app.jinja_env.filters["chatformat"] = _format_chat_content

# ── Pending chat attachments (the "+" button) ───────────────────────
# In-memory, per-session: {session_id: {"tmp_path", "filename", "text", "attached_at"}}.
# Lets a follow-up instruction in the SAME chat ("OCR this and save it
# permanently in Poetry") reach the actual attached file, not just
# whatever text was extracted from it on the first pass. Intentionally
# not persisted to disk/DB -- this is single-process, single-user, and
# a lost pending attachment after a server restart just means
# re-attaching the file, not lost data.
#
# If someone attaches a file and never explicitly saves it or deletes
# that chat, the entry (and its temp file on disk) would otherwise sit
# there forever -- exactly the kind of slow accumulation that makes a
# long-running process (hours via Tailscale/a tunnel) get gradually
# slower and eat more disk. _sweep_stale_attachments() clears anything
# older than ATTACHMENT_TTL_SECONDS; called opportunistically (cheap)
# whenever a new attachment comes in, rather than needing its own
# background thread/scheduler.
PENDING_ATTACHMENTS = {}
ATTACHMENT_TTL_SECONDS = 2 * 60 * 60  # 2 hours

def _clear_pending_attachment(session_id):
    entry = PENDING_ATTACHMENTS.pop(session_id, None)
    if entry and entry.get("tmp_path"):
        try: os.remove(entry["tmp_path"])
        except Exception: pass

def _sweep_stale_attachments():
    now = time.time()
    stale = [sid for sid, entry in PENDING_ATTACHMENTS.items()
             if now - entry.get("attached_at", now) > ATTACHMENT_TTL_SECONDS]
    for sid in stale:
        _clear_pending_attachment(sid)

# ── Config ────────────────────────────────────────────────────
def load_config():
    if not os.path.exists(CONFIG_FILE):
        return {}
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except: return {}

def save_config(cfg):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)

cfg = load_config()
if "secret_key" not in cfg:
    cfg["secret_key"] = os.urandom(24).hex()
    save_config(cfg)
app.secret_key = cfg["secret_key"]
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30)

def get_app_pw_hash(): return load_config().get("app_password_hash","")

# ── Auth -- per-account login (replaces the old single shared password) ──
# Sharing a public link (LocalTunnel/Coolify) used to mean anyone who
# opened it saw the same one login and the same chats. Now every person
# needs their own account, and each account only ever sees its own
# chats -- enforced in chats.py (list_sessions/get_session_owner), not
# just hidden in the UI.
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("username"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated

def admin_required(f):
    """
    For anything that affects the whole SHARED install rather than
    just the logged-in account's own stuff: Settings, the AI model
    switcher, memory, and the full backup. Non-admin accounts can
    still chat, upload files/images, add text, and use their own vault
    freely -- this only gates the handful of things that could affect
    (or expose secrets to) every other account on this Recall.
    """
    @wraps(f)
    def decorated(*args, **kwargs):
        username = session.get("username")
        if not username:
            return redirect(url_for("login"))
        if not accounts.is_admin(username):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Admin only."}), 403
            abort(403)
        return f(*args, **kwargs)
    return decorated

# ── Client address + login rate limit ──────────────────────────────
# Behind Tailscale / a tunnel every request arrives from 127.0.0.1; the real address is in X-Forwarded-For.
def client_ip() -> str:
    if request.remote_addr in ("127.0.0.1", "::1"):
        for h in ("CF-Connecting-IP", "X-Real-IP", "X-Forwarded-For", "Tailscale-User-Login"):
            v = request.headers.get(h, "")
            if v:
                return v.split(",")[0].strip()
    return request.remote_addr or "?"

_LOGIN_FAILS: dict = {}          # ip -> [count, locked_until]
_LOGIN_MAX_FAILS = 6
_LOGIN_LOCK_SECONDS = 15 * 60

def _login_locked(ip: str) -> int:
    rec = _LOGIN_FAILS.get(ip)
    if rec and rec[1] > time.time():
        return int(rec[1] - time.time())
    return 0

def _login_failed(ip: str) -> None:
    rec = _LOGIN_FAILS.setdefault(ip, [0, 0.0])
    if rec[1] and rec[1] <= time.time():
        rec[0], rec[1] = 0, 0.0
    rec[0] += 1
    if rec[0] >= _LOGIN_MAX_FAILS:
        rec[1] = time.time() + _LOGIN_LOCK_SECONDS
        recall_logger.warning(f"LOGIN LOCKOUT: {ip} failed {rec[0]} times; blocked for {_LOGIN_LOCK_SECONDS // 60} min")

@app.route("/favicon.svg")
def favicon_svg():
    svg = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>"
           "<stop offset='0' stop-color='#58a6ff'/><stop offset='1' stop-color='#a371f7'/></linearGradient></defs>"
           "<path d='M16 2L28 16 16 30 4 16Z' fill='url(#g)' opacity='.25'/><path d='M16 2L28 16 16 30 4 16Z' fill='none' stroke='url(#g)' stroke-width='2.2'/>"
           "<circle cx='16' cy='10' r='2.3' fill='url(#g)'/><circle cx='10' cy='18' r='2.3' fill='url(#g)'/>"
           "<circle cx='22' cy='18' r='2.3' fill='url(#g)'/><circle cx='16' cy='24' r='2.3' fill='url(#g)'/></svg>")
    return Response(svg, mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})

@app.route("/login", methods=["GET","POST"])
def login():
    if not accounts.has_any_account():
        return redirect(url_for("first_setup"))
    error = None
    if request.method == "POST":
        ip = client_ip()
        wait = _login_locked(ip)
        if wait:
            recall_logger.warning(f"LOGIN BLOCKED (too many failures): {ip}, {wait}s left")
            return render_template("login.html", error=f"Too many wrong attempts. Try again in {wait // 60 + 1} minute(s).")
        username = request.form.get("username","").strip()
        pw = request.form.get("password","")
        if accounts.verify_login(username, pw):
            _LOGIN_FAILS.pop(ip, None)
            session.clear()
            session["username"] = username.strip().lower()
            session["is_admin"] = accounts.is_admin(session["username"])
            recall_logger.info(f"LOGIN success: {session['username']} (admin={session['is_admin']}) from {client_ip()}")
            return redirect(url_for("chat"))
        why = "no username typed (blank submit or autofill)" if not username.strip() else "wrong username or password"
        _login_failed(ip)
        recall_logger.warning(f"LOGIN FAILED: {why}; username='{username}' from {ip}")
        error = "Wrong username or password."
    return render_template("login.html", error=error)

@app.route("/logout")
def logout():
    if session.get("username"):
        recall_logger.info(f"LOGOUT: {session['username']}")
    session.clear()
    return redirect(url_for("login"))

@app.route("/setup", methods=["GET","POST"])
def first_setup():
    """
    Creates an account. Doubles as both "first-run setup" (no accounts
    exist yet) AND "create an additional account" (reachable from the
    login page) -- same form either way. The very first account ever
    created automatically inherits any pre-upgrade chat history that
    had no owner yet, so upgrading never loses access to it.
    """
    is_first_ever = not accounts.has_any_account()
    error = None
    if request.method == "POST":
        username = request.form.get("username","").strip()
        # NOT stripping the password here (matches login() below) is
        # deliberate, not an oversight: this used to .strip() the
        # password before storing it, while login() used the raw,
        # unstripped value to verify -- so anyone whose password
        # happened to have a leading/trailing space (easy to introduce
        # via autofill or copy-paste) had a mismatch between what was
        # stored and what login checked against, and could never log
        # back into an account they'd just successfully created.
        pw  = request.form.get("password","")
        pw2 = request.form.get("password2","")
        if pw != pw2:
            error = "Passwords don't match."
        else:
            ok, err = accounts.create_account(username, pw)
            if not ok:
                error = err
            else:
                if is_first_ever:
                    chat_store.claim_orphan_sessions(username.strip().lower())
                session.clear()
                session["username"] = username.strip().lower()
                session["is_admin"] = accounts.is_admin(session["username"])
                recall_logger.info(f"ACCOUNT CREATED: {session['username']} (admin={session['is_admin']}) from {request.remote_addr}")
                return redirect(url_for("chat"))
    return render_template("setup.html", error=error, is_first_ever=is_first_ever)

# ── Chat ──────────────────────────────────────────────────────
@app.route("/", methods=["GET"])
@app.route("/chat", methods=["GET"])
@app.route("/chat/<session_id>", methods=["GET"])
@login_required
def chat(session_id=None):
    username = session["username"]
    ai_cfg = load_config().get("ai", {})
    has_key = bool(ai_cfg.get("api_key",""))

    if session_id is None:
        chat_store.cleanup_empty_new_chats(username)
        sid = chat_store.get_or_create_latest(username)     # reopen the latest chat; "New chat" button makes a new one
    elif chat_store.get_session_owner(session_id) != username:
        # Someone else's chat (or a stale/invalid id) -- never serve
        # another account's session just because its id was guessed or
        # bookmarked. Fall back to this account's own latest chat.
        sid = chat_store.get_or_create_latest(username)
    else:
        sid = session_id

    history = chat_store.get_messages(sid)
    all_sessions = chat_store.list_sessions(username)
    job = CHAT_JOBS.get(sid)
    return render_template("chat.html", has_key=has_key, provider=ai_cfg.get("provider",""),
        model=ai_cfg.get("model",""), history=history, current_session_id=sid, all_sessions=all_sessions,
        job_working=bool(job and job.get("status") == "working"),
        last_id=history[-1]["id"] if history else 0)

@app.route("/api/new_chat", methods=["POST"])
@login_required
def new_chat():
    sid = chat_store.create_session(session["username"], "New Chat")
    return jsonify({"session_id": sid})

@app.route("/api/delete_chat/<session_id>", methods=["POST"])
@login_required
def delete_chat(session_id):
    username = session["username"]
    if chat_store.get_session_owner(session_id) != username:
        return jsonify({"error": "Not found"}), 404
    chat_store.delete_session(session_id)
    _clear_pending_attachment(session_id)
    remaining = chat_store.list_sessions(username)
    new_sid = remaining[0]["id"] if remaining else chat_store.create_session(username)
    return jsonify({"ok": True, "redirect_session_id": new_sid})

CHAT_JOBS: dict = {}        # session_id -> {"status": "working"|"done", "started": ts}
_CHAT_JOBS_LOCK = threading.Lock()


def _run_chat_job(username: str, session_id: str, message: str, history_for_ai: list, pending, level: int = 2) -> None:
    """Runs in a background thread: the answer is saved to the chat database no matter what the browser
    does meanwhile (phone screen locked, tab reloaded, a proxy cutting a long request)."""
    q_preview = message[:120].replace("\n", " ")
    t0 = time.time()
    busy.chat_started()
    progress.bind(session_id)
    try:
        try:
            try:                                   # a self-correction ("no, I meant ...") teaches Recall
                full_hist = chat_store.get_messages(session_id)
                learning.on_user_message(session_id, [{"role": h["role"], "content": h["content"], "meta": h.get("meta", {})}
                                                      for h in full_hist[:-1]], message)
            except Exception as le:
                recall_logger.warning(f"LEARNING could not read the correction: {le}")
            result = chat_engine.chat(message, history_for_ai, pending_attachment=pending, research_level=level)
        except Exception as e:
            recall_logger.error(f"CHAT ERROR [{username}] Q: \"{q_preview}\" -- {type(e).__name__}: {e}", exc_info=True)
            result = {"reply": "⚠️ Something went wrong answering that. The details are in the log file.",
                      "doc_results": 0, "doc_sources": []}
        if result.get("direct_match"):
            outcome = "direct match (no AI)"
        elif result.get("doc_results", 0) > 0:
            outcome = f"doc search ({result['doc_results']} result(s))"
        elif "couldn't find" in result.get("reply", "").lower():
            outcome = "NOT FOUND (closest titles listed)"
        else:
            outcome = "general AI reply"
        titles = [d.get("title", "?") for d in (result.get("doc_sources") or [])][:4]
        recall_logger.info(f"CHAT [{username}] Q: \"{q_preview}\" -> {outcome} in {time.time() - t0:.1f}s"
                           + (f" | top docs: {titles}" if titles else "")
                           + (f" | attachment: {pending.get('filename')}" if pending else ""))
        if (result.get("reply") or "").lstrip().startswith("\u26a0\ufe0f"):
            recall_logger.warning(f"CHAT [{username}] the reply is a WARNING/ERROR message: "
                                  f"{result['reply'][:300].replace(chr(10), ' ')}")
        if result.get("clear_pending_attachment"):
            _clear_pending_attachment(session_id)
        chat_store.add_message(session_id, "assistant", result.get("reply", ""), {
            "memory_updated": result.get("memory_updated", False), "pdf_read": result.get("pdf_read", False),
            "sources": result.get("sources", []), "doc_results": result.get("doc_results", 0),
            "doc_sources": result.get("doc_sources", []), "file_download": result.get("file_download"),
            "images": result.get("images", []), "image_zip": result.get("image_zip"),
            "direct_match": result.get("direct_match", False)})
        sessions = {s["id"]: s for s in chat_store.list_sessions(username)}
        if session_id in sessions and sessions[session_id]["title"] == "New Chat":
            chat_store.rename_session(session_id, chat_store.auto_title_from_message(message))
    except Exception as e:
        recall_logger.error(f"CHAT JOB crashed for session {session_id}: {type(e).__name__}: {e}", exc_info=True)
        try:
            chat_store.add_message(session_id, "assistant", "⚠️ Something went wrong. Please try again.", {})
        except Exception:
            pass
    finally:
        progress.clear(session_id)
        busy.chat_finished()
        with _CHAT_JOBS_LOCK:
            CHAT_JOBS[session_id] = {"status": "done", "started": t0}


@app.route("/api/chat", methods=["POST"])
@login_required
def api_chat():
    username = session["username"]
    data = request.get_json() or {}
    message = (data.get("message", "")).strip()
    session_id = data.get("session_id", "")
    regen = bool(data.get("regenerate"))
    try:
        level = max(1, min(5, int(data.get("level", 2))))
    except Exception:
        level = 2
    if not message:
        return jsonify({"error": "Empty message"}), 400
    if not session_id:
        return jsonify({"error": "No session"}), 400
    if chat_store.get_session_owner(session_id) != username:
        recall_logger.warning(f"CHAT blocked: {username} tried to post to a session they don't own ({session_id})")
        return jsonify({"error": "Not found"}), 404
    with _CHAT_JOBS_LOCK:
        j = CHAT_JOBS.get(session_id)
        if j and j.get("status") == "working" and time.time() - j.get("started", 0) < 600:
            return jsonify({"error": "The previous question in this chat is still being answered."}), 409
        CHAT_JOBS[session_id] = {"status": "working", "started": time.time()}
    history = chat_store.get_messages(session_id)
    history_for_ai = [{"role": h["role"], "content": h["content"]} for h in history]
    pending = PENDING_ATTACHMENTS.get(session_id)
    # The question is saved FIRST, so it can never be lost, whatever happens to the page.
    after_id = chat_store.last_message_id(session_id)
    if not regen:
        chat_store.add_message(session_id, "user", message)
    threading.Thread(target=_run_chat_job, args=(username, session_id, message, history_for_ai, pending, level),
                     name=f"chat-{session_id[:6]}", daemon=True).start()
    return jsonify({"pending": True, "after_id": after_id})


@app.route("/chat/new")
@login_required
def chat_new():
    """The Recall icon: always a fresh chat (an empty one is reused instead of piling up empty chats)."""
    username = session["username"]
    sessions = chat_store.list_sessions(username)
    sid = None
    if sessions:
        latest = sessions[0]
        if latest["title"] == "New Chat" and not chat_store.get_messages(latest["id"]):
            sid = latest["id"]
    if not sid:
        sid = chat_store.create_session(username, "New Chat")
    return redirect(f"/chat/{sid}")


@app.route("/api/feedback", methods=["POST"])
@login_required
def api_feedback():
    username = session["username"]
    d = request.get_json() or {}
    sid, mid = d.get("session_id", ""), int(d.get("msg_id") or 0)
    if chat_store.get_session_owner(sid) != username:
        return jsonify({"error": "Not found"}), 404
    msgs = chat_store.get_messages(sid)
    ans = next((m for m in msgs if m["id"] == mid), None)
    if not ans:
        return jsonify({"error": "message not found"}), 404
    q = ""
    for m in reversed([m for m in msgs if m["id"] < mid]):
        if m["role"] == "user":
            q = m["content"]
            break
    docs = [[s.get("collection", ""), s.get("filename", "")] for s in (ans.get("meta", {}).get("doc_sources") or []) if s.get("filename")]
    rating = 1 if int(d.get("rating", 1)) > 0 else -1
    learning.record_feedback(sid, mid, q, ans["content"], rating, comment=(d.get("comment") or "").strip(), docs=docs)
    return jsonify({"success": True})


@app.route("/api/keyword_search", methods=["POST"])
@login_required
def api_keyword_search():
    d = request.get_json() or {}
    res = keyword_search.search(d.get("keywords") or [], mode=d.get("mode", "any"), extreme=bool(d.get("extreme", True)),
                                related=bool(d.get("related", False)))
    if res.get("error"):
        return jsonify(res), 400
    sid = d.get("session_id", "")
    msg = None
    if sid and chat_store.get_session_owner(sid) == session["username"]:
        chat_store.add_message(sid, "user", "🔎 Keyword search: " + ", ".join(res["keywords"]))
        mid = chat_store.add_message(sid, "assistant", keyword_search.as_chat_text(res), {"keyword_results": res})
        msg = {"id": mid}
        sessions = {s["id"]: s for s in chat_store.list_sessions(session["username"])}
        if sid in sessions and sessions[sid]["title"] == "New Chat":
            chat_store.rename_session(sid, "Keywords: " + ", ".join(res["keywords"])[:40])
    return jsonify({"success": True, "result": res, "message": msg})


@app.route("/api/research_levels")
@login_required
def api_research_levels():
    return jsonify({"levels": {str(k): {"name": v["name"], "estimate": research.estimate_requests(k)} for k, v in research.LEVELS.items()}})


@app.route("/api/chat_poll/<session_id>", methods=["GET"])
@login_required
def api_chat_poll(session_id):
    username = session["username"]
    if chat_store.get_session_owner(session_id) != username:
        return jsonify({"error": "Not found"}), 404
    try:
        after = int(request.args.get("after", "0"))
    except ValueError:
        after = 0
    job = CHAT_JOBS.get(session_id)
    working = bool(job and job.get("status") == "working")
    msgs = [m for m in chat_store.get_messages_after(session_id, after) if m["role"] == "assistant"]
    title = next((s["title"] for s in chat_store.list_sessions(username) if s["id"] == session_id), "")
    return jsonify({"working": working and not msgs, "messages": msgs, "title": title,
                    "progress": progress.get(session_id) if working and not msgs else ""})


@app.route("/api/rename_chat", methods=["POST"])
@login_required
def rename_chat():
    data = request.get_json()
    sid = data.get("session_id","")
    if chat_store.get_session_owner(sid) != session["username"]:
        return jsonify({"error": "Not found"}), 404
    chat_store.rename_session(sid, data.get("title","New Chat").strip()[:60])
    return jsonify({"ok": True})

@app.route("/export_chat/<session_id>")
@login_required
def export_chat(session_id):
    username = session["username"]
    if chat_store.get_session_owner(session_id) != username:
        abort(404)
    messages = chat_store.get_messages(session_id)
    sessions = {s["id"]: s for s in chat_store.list_sessions(username)}
    title = sessions.get(session_id, {}).get("title", "Chat")
    lines = ["Recall — Chat Export", f"Title: {title}",
             f"Exported: {datetime.now().strftime('%Y-%m-%d %H:%M')}", "="*50, ""]
    for m in messages:
        who = "YOU" if m["role"] == "user" else "RECALL"
        ts = m.get("created_at", "").split("T")[0]
        lines.append(f"[{ts}] {who}:")
        lines.append(m["content"])
        lines.append("")
    content = "\n".join(lines)
    safe_title = re.sub(r"[^\w\-_ ]", "_", title)[:40] or "chat"
    return Response(content, mimetype="text/plain",
        headers={"Content-Disposition": f"attachment; filename=recall_{safe_title}.txt"})

# ── Quick attach-to-chat (the "+" button) ───────────────────────
@app.route("/api/chat_attach", methods=["POST"])
@login_required
def chat_attach():
    """
    Reads an uploaded file's text content (doc/PDF/txt) so it can be
    injected into the NEXT chat message as context. The file itself is
    ALSO kept on disk (keyed by session_id in PENDING_ATTACHMENTS)
    rather than deleted immediately, so a follow-up instruction in the
    same chat -- "OCR this and save it permanently in Poetry" -- can
    still reach the actual PDF, not just whatever text was extracted
    from it on this first, quick pass. See chat_engine._handle_save_action.
    Cleared automatically once such a save succeeds, or the chat is
    deleted (_clear_pending_attachment).
    """
    f = request.files.get("file")
    session_id = request.form.get("session_id", "")
    if not f or not f.filename:
        return jsonify({"success": False, "error": "No file provided."}), 400

    _sweep_stale_attachments()
    ext = os.path.splitext(f.filename)[1].lower()
    recall_logger.info(f"ATTACH [{session.get('username')}]: received '{f.filename}' for chat {session_id[:8]}")
    tmp_path = os.path.join(paths.TEMP_DIR, f"attach_{os.urandom(6).hex()}{ext}")
    os.makedirs(os.path.dirname(tmp_path), exist_ok=True)
    f.save(tmp_path)

    text = ""
    try:
        if ext == ".pdf":
            text, err = chat_engine.read_pdf_from_path(tmp_path)
            if err:
                try: os.remove(tmp_path)
                except Exception: pass
                return jsonify({"success": False, "error": err})
        elif ext in (".txt", ".md"):
            with open(tmp_path, "r", encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
        elif ext in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"):
            if session_id:
                _clear_pending_attachment(session_id)
                PENDING_ATTACHMENTS[session_id] = {"tmp_path": tmp_path, "filename": f.filename, "text": "", "attached_at": time.time()}
            return jsonify({"success": True, "type": "image", "filename": f.filename,
                             "note": "Image attached -- describe what you'd like help with."})
        else:
            try: os.remove(tmp_path)
            except Exception: pass
            return jsonify({"success": False, "error": f"Unsupported file type: {ext}"})

        if session_id:
            _clear_pending_attachment(session_id)  # a new attachment replaces any previous one
            PENDING_ATTACHMENTS[session_id] = {"tmp_path": tmp_path, "filename": f.filename, "text": text, "attached_at": time.time()}
        else:
            # No session to track it against (shouldn't normally happen) --
            # behave like before rather than leak a temp file forever.
            try: os.remove(tmp_path)
            except Exception: pass

        recall_logger.info(f"ATTACH [{session.get('username')}]: '{f.filename}' read OK -- {len(text)} characters "
                           f"({'looks scanned/low quality' if search_engine._looks_low_quality(text) else 'clean text'})")
        preview = text[:200] + ("..." if len(text) > 200 else "")
        return jsonify({"success": True, "type": "text", "filename": f.filename,
                         "text": text, "preview": preview})
    except Exception as e:
        try: os.remove(tmp_path)
        except Exception: pass
        return jsonify({"success": False, "error": str(e)})

# ── File / image delivery ────────────────────────────────────
@app.route("/download_doc/<collection>/<filename>")
@login_required
def download_doc(collection, filename):
    fpath = os.path.join(search_engine.COLLECTIONS_DIR, collection, filename)
    if not os.path.exists(fpath):
        return "File not found", 404
    return send_file(fpath, as_attachment=True, download_name=filename)

@app.route("/image/<filename>")
@login_required
def serve_image(filename):
    fpath = os.path.join(images_module.IMAGES_DIR, filename)
    if not os.path.exists(fpath):
        return "Image not found", 404
    try:
        # max_age lets the browser cache thumbnails instead of re-fetching
        # them every time you page back and forth through the gallery.
        return send_file(fpath, max_age=3600)
    except (ConnectionError, BrokenPipeError, ValueError) as e:
        # A client that navigates away or cancels a request mid-transfer
        # (very easy to do when a page tries to load hundreds of images
        # at once, which the /images page no longer does -- see
        # IMAGES_PER_PAGE above) can make the underlying socket/file
        # look "closed" from here. Genuinely harmless -- the browser
        # just didn't want the rest of this one image -- so it's logged
        # as a single quiet line instead of a full scary traceback.
        recall_logger.info(f"Image request for '{filename}' didn't complete (client likely navigated away): {e}")
        return "", 499

@app.route("/download_images_zip/<zip_token>")
@login_required
def download_images_zip(zip_token):
    zip_path = os.path.join(images_module.ZIP_TEMP_DIR, zip_token)
    if not os.path.exists(zip_path):
        return "Zip not found or expired", 404
    return send_file(zip_path, as_attachment=True, download_name=zip_token)

# ── Images management page ───────────────────────────────────
IMAGES_PER_PAGE = 60  # was rendering every image at once (969 in one real case) --
                       # that's what caused hundreds of simultaneous /image/<file>
                       # requests on page load, which is what was flooding the log
                       # and making the page slow to open/scroll.

@app.route("/images", methods=["GET"])
@login_required
def images_page():
    all_images = images_module.list_images()
    all_people = images_module.list_all_people()

    page = request.args.get("page", 1, type=int)
    if page < 1:
        page = 1
    total_images = len(all_images)
    total_pages = max(1, (total_images + IMAGES_PER_PAGE - 1) // IMAGES_PER_PAGE)
    page = min(page, total_pages)
    start = (page - 1) * IMAGES_PER_PAGE
    page_images = all_images[start:start + IMAGES_PER_PAGE]

    return render_template("images.html", images=page_images, people=all_people,
                            page=page, total_pages=total_pages, total_images=total_images)

@app.route("/api/upload_image", methods=["POST"])
@login_required
def api_upload_image():
    f = request.files.get("file")
    people_raw = request.form.get("people", "")
    note = request.form.get("note", "")
    if not f or not f.filename:
        return jsonify({"success": False, "error": "No file provided."})
    people = [p.strip() for p in people_raw.split(",") if p.strip()]
    if not people:
        return jsonify({"success": False, "error": "Tag at least one person's name."})
    result = images_module.save_image(f, f.filename, people, note)
    return jsonify(result)

# ── Bulk image OCR upload (whole folders at once) ───────────────────
# Background-threaded so hundreds of images (each needing a Gemini/
# Tesseract OCR call) don't hold the HTTP request open for minutes --
# the browser gets a job_id immediately and polls for progress.
BULK_OCR_JOBS = {}
BULK_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")

def _cleanup_old_bulk_jobs():
    now = time.time()
    for tok in [t for t, v in BULK_PENDING.items() if now - v["created"] > 2 * 3600]:
        try:
            import shutil as _sh
            _sh.rmtree(BULK_PENDING.pop(tok)["tmp_dir"], ignore_errors=True)
        except Exception:
            pass
    stale = [jid for jid, j in BULK_OCR_JOBS.items()
             if j["finished"] and now - j.get("started_at", now) > 3600]
    for jid in stale:
        BULK_OCR_JOBS.pop(jid, None)

@app.route("/api/bulk_image_upload", methods=["POST"])
@login_required
def api_bulk_image_upload():
    """
    Accepts many files at once -- including a whole folder (and its
    subfolders) via the browser's folder picker, which sends each
    file's path as file.filename (e.g. "New items/photo1.jpg"). Saves
    them to a temp folder immediately (fast) and processes OCR for
    each in a background thread, so this request returns right away
    with a job_id rather than blocking for as long as hundreds of
    OCR calls take.
    """
    files = request.files.getlist("files")
    if not files:
        return jsonify({"success": False, "error": "No files provided."}), 400

    _cleanup_old_bulk_jobs()
    username = session["username"]
    job_id = uuid.uuid4().hex[:12]
    tmp_dir = os.path.join(paths.TEMP_DIR, f"bulk_{job_id}")
    os.makedirs(tmp_dir, exist_ok=True)

    saved = []
    for f in files:
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in BULK_IMAGE_EXTENSIONS:
            continue
        # Folder uploads give relative paths like "New items/photo1.jpg";
        # flatten into a safe single filename but keep the folder name in
        # it so results stay distinguishable and same-named files from
        # different subfolders in one run don't overwrite each other.
        rel = f.filename.replace("\\", "/")
        safe_name = ascii_filename(rel.replace("/", "__"), default_prefix="image")
        dest = os.path.join(tmp_dir, safe_name)
        f.save(dest)
        saved.append((dest, safe_name))

    if not saved:
        try: os.rmdir(tmp_dir)
        except Exception: pass
        return jsonify({"success": False, "error": "No valid image files found (jpg/png/gif/webp/bmp)."}), 400

    # Fingerprint every file; any that Gemini already read before is a duplicate.
    shas, dups = {}, {}
    for dest, safe_name in saved:
        try:
            shas[safe_name] = ocr_registry.sha256_file(dest)
            rec = ocr_registry.lookup(shas[safe_name])
            if rec:
                dups[safe_name] = rec
        except Exception as e:
            recall_logger.warning(f"Bulk OCR [{username}]: could not fingerprint {safe_name}: {e}")

    choice = ocr_registry.get_choice()
    recall_logger.info(f"Bulk OCR [{username}]: {len(saved)} image(s) received, {len(dups)} already read by Gemini "
                       f"(saved duplicate choice: {choice}).")
    if dups and choice == "ask":
        token = uuid.uuid4().hex[:12]
        BULK_PENDING[token] = {"saved": saved, "shas": shas, "dups": dups, "tmp_dir": tmp_dir,
                               "username": username, "created": time.time()}
        return jsonify({"success": True, "needs_decision": True, "token": token, "total": len(saved),
                        "duplicates": [{"filename": n, "when": r.get("when"), "saved_as": r.get("saved_as")}
                                       for n, r in dups.items()]})
    skip = set(dups) if (dups and choice == "skip") else set()
    _launch_bulk_job(job_id, username, tmp_dir, saved, shas, skip)
    return jsonify({"success": True, "job_id": job_id, "total": len(saved), "skipped_duplicates": len(skip)})


BULK_PENDING = {}   # token -> files waiting for the user's skip/re-OCR decision

def _launch_bulk_job(job_id, username, tmp_dir, saved, shas, skip_names):
    BULK_OCR_JOBS[job_id] = {
        "total": len(saved), "done": 0, "current": "", "finished": False,
        "results": [], "username": username, "started_at": time.time(),
    }

    def run_job():
        from ocr import smart_ocr
        job = BULK_OCR_JOBS[job_id]
        for dest, safe_name in saved:
            job["current"] = safe_name
            if safe_name in skip_names:
                recall_logger.info(f"Bulk OCR [{username}]: {safe_name} skipped -- already read by Gemini.")
                job["results"].append({"filename": safe_name, "success": True, "skipped": True,
                                       "ocr_method": "skipped (already OCR'd)", "extracted_chars": 0})
                try: os.remove(dest)
                except Exception: pass
                job["done"] += 1
                continue
            recall_logger.info(f"Bulk OCR [{username}]: {safe_name} ({job['done'] + 1}/{job['total']})...")
            t0 = time.time()
            try:
                ocr_result = smart_ocr.ocr_image_file(dest)
                if ocr_result.get("error"):
                    raise RuntimeError(ocr_result["error"])
                ocr_text = ocr_result.get("text", "")
                save_result = images_module.save_image_from_path(dest, safe_name, ocr_text=ocr_text)
                method = ocr_result.get("method")
                recall_logger.info(f"Bulk OCR [{username}]: {safe_name}: {len(ocr_text)} chars via {method} "
                                   f"in {time.time() - t0:.1f}s, saved={save_result.get('success', False)}")
                if not ocr_text.strip():
                    recall_logger.warning(f"Bulk OCR [{username}]: {safe_name}: NO TEXT was found in this image.")
                if method == "gemini" and save_result.get("success") and safe_name in shas:
                    ocr_registry.record(shas[safe_name], filename=safe_name, kind="image", destination="images",
                                        saved_as=save_result.get("filename"), chars=len(ocr_text),
                                        mode="quote-image", gemini=True, partial=False)
                job["results"].append({
                    "filename": safe_name,
                    "success": save_result.get("success", False),
                    "ocr_method": method,
                    "extracted_chars": len(ocr_text),
                })
            except Exception as e:
                recall_logger.warning(f"Bulk OCR [{username}] failed for {safe_name}: {type(e).__name__}: {e} "
                                      f"-- skipping, continuing with the rest.", exc_info=True)
                job["results"].append({"filename": safe_name, "success": False, "error": str(e)})
            finally:
                try: os.remove(dest)
                except Exception: pass
                job["done"] += 1
        job["finished"] = True
        try: os.rmdir(tmp_dir)
        except Exception: pass
        ok_count = sum(1 for r in job["results"] if r.get("success") and not r.get("skipped"))
        skipped = sum(1 for r in job["results"] if r.get("skipped"))
        empty = sum(1 for r in job["results"] if r.get("success") and not r.get("skipped") and not r.get("extracted_chars"))
        recall_logger.info(f"Bulk OCR [{username}] job {job_id} finished: {ok_count}/{job['total']} saved, "
                           f"{skipped} skipped as duplicates, {empty} saved WITHOUT any readable text.")

    threading.Thread(target=run_job, daemon=True).start()


@app.route("/api/bulk_image_resolve", methods=["POST"])
@login_required
def api_bulk_image_resolve():
    """Second step when some bulk images were already read by Gemini: skip them or read again."""
    data = request.get_json() or {}
    pend = BULK_PENDING.pop(data.get("token", ""), None)
    if not pend or pend["username"] != session["username"]:
        return jsonify({"success": False, "error": "That upload expired. Please choose the images again."}), 404
    choice = data.get("choice")
    if choice not in ("skip", "redo"):
        return jsonify({"success": False, "error": "Choose skip or re-OCR."}), 400
    if data.get("remember"):
        ocr_registry.set_choice(choice)
        recall_logger.info(f"Bulk OCR [{pend['username']}]: remembered duplicate choice '{choice}'")
    skip = set(pend["dups"]) if choice == "skip" else set()
    job_id = uuid.uuid4().hex[:12]
    _launch_bulk_job(job_id, pend["username"], pend["tmp_dir"], pend["saved"], pend["shas"], skip)
    return jsonify({"success": True, "job_id": job_id, "total": len(pend["saved"]), "skipped_duplicates": len(skip)})

@app.route("/api/bulk_image_status/<job_id>", methods=["GET"])
@login_required
def api_bulk_image_status(job_id):
    job = BULK_OCR_JOBS.get(job_id)
    if not job or job["username"] != session["username"]:
        return jsonify({"error": "Job not found."}), 404
    return jsonify({
        "total": job["total"], "done": job["done"], "current": job["current"],
        "finished": job["finished"], "results": job["results"],
    })

@app.route("/api/delete_image", methods=["POST"])
@login_required
def api_delete_image():
    data = request.get_json()
    ok = images_module.delete_image(data.get("filename", ""))
    return jsonify({"success": ok})

# ── Media ingestion ───────────────────────────────────────────
@app.route("/media", methods=["GET"])
@login_required
def media_page():
    cols = search_engine.list_collections()
    deps = media_ingest.check_dependencies()
    return render_template("media.html", collections=cols, deps=deps)

@app.route("/api/ingest_link", methods=["POST"])
@login_required
def api_ingest_link():
    data = request.get_json()
    url  = data.get("url","").strip()
    col  = data.get("collection","").strip()
    lang = data.get("language","").strip() or None
    if not url or not col:
        return jsonify({"success": False, "error": "URL and collection required."}), 400
    if media_ingest.is_google_drive_link(url):
        result = media_ingest.ingest_google_drive(url, col, language=lang)
    elif media_ingest.is_playlist_link(url):
        result = media_ingest.ingest_playlist(url, col, language=lang)
    else:
        result = media_ingest.ingest_link(url, col, language=lang)
    return jsonify(result)

@app.route("/api/ingest_local", methods=["POST"])
@login_required
def api_ingest_local():
    data = request.get_json()
    path = data.get("path","").strip().strip('"')
    col  = data.get("collection","").strip()
    lang = data.get("language","").strip() or None
    if not path or not col:
        return jsonify({"success": False, "error": "Path and collection required."}), 400
    if os.path.isdir(path):
        scan = media_ingest.scan_folder(path)
        results = []
        for doc in scan["documents"]:
            results.append(media_ingest.ingest_local_document(doc, col))
        for vid in scan["videos"] + scan["audio"]:
            results.append(media_ingest.ingest_local_media(vid, col, language=lang))
        succeeded = sum(1 for r in results if r.get("success"))
        return jsonify({"success": True, "batch": True, "total": len(results),
                         "succeeded": succeeded, "results": results})
    ext = os.path.splitext(path)[1].lower()
    if ext in media_ingest.VIDEO_EXTENSIONS + media_ingest.AUDIO_EXTENSIONS:
        result = media_ingest.ingest_local_media(path, col, language=lang)
    else:
        result = media_ingest.ingest_local_document(path, col)
    return jsonify(result)

# ── WhatsApp chat import ──────────────────────────────────────────
# Every dated message of an exported chat becomes its OWN small document, so
# hadith / poetry / kalaam / notes / rules can never blend into each other.
# Two steps: (1) read + preview -- nothing is saved yet, (2) import.
WA_SESSIONS = {}     # token -> {"work_dir", "export", "parsed", "username", "created"}
WA_JOBS = {}         # job_id -> progress dict (background OCR + indexing)
WA_SESSION_TTL = 2 * 60 * 60

def _wa_sweep():
    now = time.time()
    for tok in [t for t, v in WA_SESSIONS.items() if now - v["created"] > WA_SESSION_TTL]:
        shutil_rmtree_quiet(WA_SESSIONS.pop(tok)["work_dir"])
    for jid in [j for j, v in WA_JOBS.items() if v.get("finished") and now - v["started_at"] > 3600]:
        WA_JOBS.pop(jid, None)

def shutil_rmtree_quiet(path):
    import shutil
    try: shutil.rmtree(path, ignore_errors=True)
    except Exception: pass

@app.route("/whatsapp")
@login_required
def whatsapp_page():
    return render_template("whatsapp.html", collections=search_engine.list_collections())

@app.route("/api/whatsapp_preview", methods=["POST"])
@login_required
def api_whatsapp_preview():
    username = session["username"]
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"success": False, "error": "Choose the exported chat file first."}), 400
    _wa_sweep()
    token = uuid.uuid4().hex[:12]
    work_dir = os.path.join(paths.TEMP_DIR, f"wa_{token}")
    os.makedirs(work_dir, exist_ok=True)
    ext = os.path.splitext(f.filename)[1].lower()
    upload_path = os.path.join(work_dir, "upload" + ext)
    t0 = time.time()
    try:
        f.save(upload_path)
        recall_logger.info(f"WhatsApp [{username}]: received '{f.filename}' ({os.path.getsize(upload_path)} bytes)")
        export = whatsapp_import.load_export(upload_path, os.path.join(work_dir, "x"))
        parsed = whatsapp_import.parse_chat_text(export["text"])
        pv = whatsapp_import.preview(parsed)
    except ValueError as e:
        recall_logger.warning(f"WhatsApp [{username}]: rejected '{f.filename}': {e}")
        shutil_rmtree_quiet(work_dir)
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        recall_logger.error(f"WhatsApp [{username}]: preview failed for '{f.filename}': {type(e).__name__}: {e}", exc_info=True)
        shutil_rmtree_quiet(work_dir)
        return jsonify({"success": False, "error": f"Could not read that file: {e}"}), 500
    if pv["entries"] == 0:
        shutil_rmtree_quiet(work_dir)
        recall_logger.warning(f"WhatsApp [{username}]: no dated messages found in '{f.filename}'")
        return jsonify({"success": False, "error": "No dated messages were found. Is this a WhatsApp 'Export chat' file?"}), 400

    WA_SESSIONS[token] = {"work_dir": work_dir, "export": export, "parsed": parsed,
                          "username": username, "created": time.time()}
    recall_logger.info(f"WhatsApp [{username}]: preview ready in {time.time() - t0:.1f}s -- {pv['entries']} entries on "
                       f"{pv['distinct_dates']} dates, skipped={pv['skipped']}, date format: {pv['date_format']}, "
                       f"categories={pv['categories']}")
    return jsonify({"success": True, "token": token, "preview": pv,
                    "chat_name": whatsapp_import.guess_chat_name(export["source_name"] if f.filename.lower().endswith(".zip") else f.filename)})

@app.route("/api/whatsapp_import", methods=["POST"])
@login_required
def api_whatsapp_import():
    username = session["username"]
    data = request.get_json() or {}
    sess = WA_SESSIONS.get(data.get("token", ""))
    if not sess or sess["username"] != username:
        return jsonify({"success": False, "error": "That upload expired. Choose the file again."}), 404
    chat_name = (data.get("chat_name") or "").strip() or "WhatsApp chat"
    auto_sort = bool(data.get("auto_sort"))
    collection = (data.get("collection") or "").strip()
    ocr_images = bool(data.get("ocr_images"))
    import_pdfs = bool(data.get("import_pdfs"))
    t0 = time.time()
    recall_logger.info(f"WhatsApp [{username}]: import started -- chat='{chat_name}', "
                       f"{'auto-sort' if auto_sort else 'collection=' + collection}, ocr_images={ocr_images}, import_pdfs={import_pdfs}")
    try:
        res = whatsapp_import.import_entries(sess["parsed"], chat_name, collection, auto_sort,
                                             attach_files=sess["export"]["attach_files"], import_pdfs=import_pdfs,
                                             keep_image_only=ocr_images)
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        recall_logger.error(f"WhatsApp [{username}]: import crashed: {type(e).__name__}: {e}", exc_info=True)
        return jsonify({"success": False, "error": f"Import failed: {e}"}), 500

    recall_logger.info(f"WhatsApp [{username}]: wrote {len(res['written'])} entries, {len(res['failed'])} failed, "
                       f"by collection={res['by_collection']} in {time.time() - t0:.1f}s")

    job_id = uuid.uuid4().hex[:12]
    images_todo = []
    if ocr_images:
        for w in res["written"]:
            for a in w["attachments"]:
                if a.lower().endswith(whatsapp_import.IMAGE_EXTS):
                    path = sess["export"]["attach_files"].get(a.lower())
                    if path: images_todo.append((w["collection"], w["filename"], a, path))
                    else: recall_logger.warning(f"WhatsApp [{username}]: image '{a}' is named in the chat but is not in the zip")
    job = {"stage": "queued", "username": username, "started_at": time.time(), "finished": False,
           "images_total": len(images_todo), "images_done": 0, "images_with_text": 0, "images_failed": 0,
           "note": "", "indexed_seconds": None}
    WA_JOBS[job_id] = job
    token = data.get("token")

    def run_job():
        try:
            if images_todo:
                from ocr import smart_ocr
                if not smart_ocr.is_available():
                    job["note"] = "Image OCR skipped: no Gemini key set in Settings."
                    recall_logger.warning(f"WhatsApp [{username}]: {job['note']}")
                else:
                    job["stage"] = "ocr"
                    for col, fname, img_name, path in images_todo:
                        recall_logger.info(f"WhatsApp [{username}]: OCR {img_name} ({job['images_done'] + 1}/{job['images_total']}) for {col}/{fname}")
                        try:
                            r = smart_ocr.ocr_image_file(path, polish=False)
                            if r.get("error"):
                                raise RuntimeError(r["error"])
                            txt = r.get("text", "")
                            if txt.strip():
                                whatsapp_import.append_image_text(col, fname, img_name, txt)
                                job["images_with_text"] += 1
                                recall_logger.info(f"WhatsApp [{username}]: OCR {img_name}: {len(txt)} chars via {r.get('method')}")
                            else:
                                recall_logger.info(f"WhatsApp [{username}]: OCR {img_name}: no readable text")
                        except Exception as e:
                            job["images_failed"] += 1
                            recall_logger.warning(f"WhatsApp [{username}]: OCR failed for {img_name}: {type(e).__name__}: {e}", exc_info=True)
                        finally:
                            job["images_done"] += 1
            # Index the new entries NOW, in the background, instead of letting the
            # next chat/search request pay for it while the user waits.
            job["stage"] = "indexing"
            ti = time.time()
            recall_logger.info(f"WhatsApp [{username}]: indexing {len(res['written'])} new entries (keyword + semantic)...")
            search_engine._last_full_scan = 0.0
            search_engine._ensure_index_fresh()
            job["indexed_seconds"] = round(time.time() - ti, 1)
            recall_logger.info(f"WhatsApp [{username}]: indexing finished in {job['indexed_seconds']}s")
        except Exception as e:
            job["note"] = f"Background step failed: {e}"
            recall_logger.error(f"WhatsApp [{username}]: background job crashed: {type(e).__name__}: {e}", exc_info=True)
        finally:
            job["stage"] = "done"
            job["finished"] = True
            s2 = WA_SESSIONS.pop(token, None)
            if s2: shutil_rmtree_quiet(s2["work_dir"])
            recall_logger.info(f"WhatsApp [{username}]: all done for '{chat_name}' (total {time.time() - t0:.1f}s)")

    threading.Thread(target=run_job, daemon=True).start()
    return jsonify({"success": True, "job_id": job_id, "written": len(res["written"]),
                    "failed": res["failed"], "by_collection": res["by_collection"],
                    "pdfs_imported": res["pdfs_imported"], "pdfs_missing": res["pdfs_missing"],
                    "attachment_only_skipped": res["attachment_only_skipped"],
                    "images_queued": len(images_todo)})

@app.route("/api/whatsapp_status/<job_id>")
@login_required
def api_whatsapp_status(job_id):
    job = WA_JOBS.get(job_id)
    if not job or job["username"] != session["username"]:
        return jsonify({"error": "Job not found."}), 404
    return jsonify({k: job[k] for k in ("stage", "finished", "images_total", "images_done",
                                         "images_with_text", "images_failed", "note", "indexed_seconds")})

# ── Search ────────────────────────────────────────────────────
@app.route("/search")
@login_required
def search():
    query   = request.args.get("q","").strip()
    col     = request.args.get("col","all")
    results = search_engine.search(query, col) if query else []
    return render_template("search.html", query=query, results=results,
        collections=search_engine.list_collections(), selected_col=col)

@app.route("/api/deep_search", methods=["POST"])
@login_required
def api_deep_search():
    """
    Exhaustive, page-by-page, exact/fuzzy/AI-verified quote search
    across every PDF/doc -- slower than the normal index-based search
    on purpose, for when the normal search couldn't pinpoint an exact
    quote/passage. See precise_extract.py.
    """
    data = request.get_json()
    query = (data.get("query", "")).strip()
    col = data.get("collection", "all")
    if not query:
        return jsonify({"success": False, "error": "Empty query."}), 400
    hits = precise_extract.find_quote(query, collection_filter=col)
    return jsonify({"success": True, "hits": hits, "count": len(hits)})

# ── Collections ───────────────────────────────────────────────
@app.route("/api/reprocess_pdfs", methods=["POST"])
@login_required
def api_reprocess_pdfs():
    """
    Clears all cached PDF text extractions so every PDF gets re-read
    with the current (potentially improved) extraction pipeline instead
    of serving old cached text. Useful after upgrading Recall's PDF
    extraction, or if a specific PDF's search results look garbled.
    """
    count = search_engine.reprocess_all_pdfs()
    return jsonify({"success": True, "cleared": count})

@app.route("/collections", methods=["GET","POST"])
@login_required
def collections_page():
    msg = err = None
    if request.method == "POST":
        action = request.form.get("action","")
        if action == "create":
            name = request.form.get("name","").strip()
            r = search_engine.create_collection(name)
            msg = f"Collection '{r.get('name')}' created." if r["success"] else None
            err = r.get("error") if not r["success"] else None
        elif action == "delete":
            name = request.form.get("name","").strip()
            r = search_engine.delete_collection(name)
            msg = f"Collection '{name}' deleted." if r["success"] else None
            err = r.get("error") if not r["success"] else None
        elif action == "rename":
            old = request.form.get("old_name","").strip()
            new = request.form.get("new_name","").strip()
            r = search_engine.rename_collection(old, new)
            msg = f"Renamed to '{r.get('name')}'." if r["success"] else None
            err = r.get("error") if not r["success"] else None
    stats = search_engine.collection_stats()
    return render_template("collections.html", stats=stats, message=msg, error=err)

@app.route("/collection/<name>")
@login_required
def collection_view(name):
    docs = search_engine.list_documents(name)
    return render_template("collection.html", name=name, docs=docs)

@app.route("/doc/<collection>/<filename>")
@login_required
def view_doc(collection, filename):
    text = search_engine.get_document(collection, filename)
    meta = search_engine.get_metadata(collection, filename)
    return render_template("doc.html", collection=collection, filename=filename, text=text, meta=meta)

@app.route("/api/delete_doc", methods=["POST"])
@login_required
def api_delete_doc():
    data = request.get_json()
    result = search_engine.delete_document(data.get("collection",""), data.get("filename",""))
    return jsonify(result)

@app.route("/add_doc", methods=["GET","POST"])
@login_required
def add_doc():
    cols = search_engine.list_collections()
    msg = err = None
    if request.method == "POST":
        col     = request.form.get("collection","").strip()
        title   = request.form.get("title","").strip()
        content = request.form.get("content","").strip()
        if not col or not title or not content:
            err = "All fields required."
        elif search_engine.add_document(col, title, content):
            msg = f"'{title}' saved to {col}."
        else:
            err = "Save failed."
    return render_template("add_doc.html", collections=cols, message=msg, error=err)

@app.route("/upload", methods=["GET","POST"])
@login_required
def upload_file():
    cols = search_engine.list_collections()
    msg = err = None
    if request.method == "POST":
        col = request.form.get("collection","").strip()
        f   = request.files.get("file")
        if not col or not f or not f.filename:
            err = "Choose a collection and a file."
        else:
            safe = ascii_filename(f.filename, default_prefix="file")
            col_path = os.path.join(search_engine.COLLECTIONS_DIR, col)
            os.makedirs(col_path, exist_ok=True)
            f.save(os.path.join(col_path, safe))
            msg = f"'{safe}' uploaded to {col}."
    return render_template("upload.html", collections=cols, message=msg, error=err)

# ── Vault (one per account -- see vault.py) ─────────────────────
@app.route("/vault", methods=["GET","POST"])
@login_required
def vault():
    username = session["username"]
    if not credential_vault.HAS_CRYPTO:
        return render_template("vault_error.html", msg="Install cryptography: pip install cryptography")
    if not credential_vault.vault_exists(username):
        msg = err = None
        if request.method == "POST" and request.form.get("action")=="init":
            pw = request.form.get("new_vault_pw","").strip()
            if len(pw) < 4: err = "At least 4 characters."
            else:
                credential_vault.set_master_password(username, pw)
                msg = "Vault created!"
        return render_template("vault_init.html", error=err, message=msg)
    action   = request.form.get("action","list")
    vault_pw = request.form.get("vault_password","").strip()
    results = msg = err = None
    needs_pw = True
    if request.method == "POST" and vault_pw:
        if not credential_vault.check_password(username, vault_pw):
            err = "Wrong vault password."
        else:
            needs_pw = False
            if action == "search":
                results = credential_vault.search_credentials(username, request.form.get("query",""), vault_pw)
            elif action == "add":
                n = request.form.get("cred_name","").strip()
                v = request.form.get("cred_value","").strip()
                note = request.form.get("cred_note","").strip()
                if n and v:
                    credential_vault.add_credential(username, n, v, note, vault_pw)
                    msg = f"'{n}' saved."
                else: err = "Name and value required."
            elif action == "delete":
                n = request.form.get("cred_name","").strip()
                credential_vault.delete_credential(username, n, vault_pw)
                msg = f"'{n}' deleted."
            elif action == "list":
                results = [{"name":n,"value":"●●●●●●●●","note":""}
                           for n in credential_vault.list_credentials(username, vault_pw)]
    return render_template("vault.html", needs_password=needs_pw, results=results, message=msg, error=err)

@app.route("/api/change_vault_password", methods=["POST"])
@login_required
def api_change_vault_password():
    data = request.get_json()
    old_pw = data.get("old_password", "")
    new_pw = data.get("new_password", "")
    if len(new_pw) < 4:
        return jsonify({"success": False, "error": "New password must be at least 4 characters."})
    ok = credential_vault.change_master_password(session["username"], old_pw, new_pw)
    if ok:
        return jsonify({"success": True})
    return jsonify({"success": False, "error": "Current vault password is incorrect."})

# ── Memory ────────────────────────────────────────────────────
@app.route("/memory", methods=["GET","POST"])
@login_required
@admin_required
def memory_page():
    mem = mem_module.load()
    msg = err = None
    if request.method == "POST":
        action = request.form.get("action","")
        if action == "add_rule":
            rule = request.form.get("rule","").strip()
            if rule: mem_module.add_rule(rule); msg = "Saved permanently to memory."
            else: err = "Empty rule."
        elif action == "add_fact":
            k = request.form.get("fact_key","").strip()
            v = request.form.get("fact_value","").strip()
            if k and v: mem_module.add_fact(k, v); msg = f"Fact '{k}' saved."
            else: err = "Key and value required."
        elif action == "delete_rule":
            idx = int(request.form.get("index","0"))
            mem_module.remove_rule(idx); msg = "Rule removed."
        elif action == "clear_all":
            mem_module.clear_all(); msg = "Memory cleared."
        mem = mem_module.load()
    return render_template("memory.html", mem=mem, message=msg, error=err)

# ── Model list (dynamic, fixes stale-model 404s) ────────────────
@app.route("/api/fetch_models", methods=["POST"])
@login_required
@admin_required
def api_fetch_models():
    data = request.get_json()
    provider = data.get("provider", "")
    api_key = data.get("api_key", "")
    if not api_key:
        return jsonify({"success": False, "error": "Enter an API key first."})
    result = chat_engine.fetch_available_models(provider, api_key)
    return jsonify(result)

@app.route("/api/list_current_provider_models", methods=["GET"])
@login_required
@admin_required
def api_list_current_provider_models():
    """For the chat page's quick model-switcher dropdown -- uses the
    API key already stored server-side, never sends it to the client."""
    ai_cfg = load_config().get("ai", {})
    provider = ai_cfg.get("provider", "")
    api_key = ai_cfg.get("api_key", "")
    if not provider or not api_key:
        return jsonify({"success": False, "error": "No AI provider configured."})
    result = chat_engine.fetch_available_models(provider, api_key)
    result["current_model"] = ai_cfg.get("model", "")
    return jsonify(result)

@app.route("/api/switch_model", methods=["POST"])
@login_required
@admin_required
def api_switch_model():
    """Lets the chat page's model-switcher change the active model on the fly."""
    data = request.get_json()
    model = data.get("model", "").strip()
    if not model:
        return jsonify({"success": False, "error": "No model specified."})
    cfg = load_config()
    cfg.setdefault("ai", {})["model"] = model
    save_config(cfg)
    return jsonify({"success": True, "model": model})

# ── Settings ──────────────────────────────────────────────────
@app.route("/settings", methods=["GET","POST"])
@login_required
@admin_required
def settings():
    msg = err = None
    cfg = load_config()
    if request.method == "POST":
        action = request.form.get("action","")
        if action == "save_ai":
            provider = request.form.get("provider","").strip()
            api_key  = request.form.get("api_key","").strip()
            model    = request.form.get("model","").strip()
            if not api_key: err = "API key cannot be empty."
            else:
                cfg["ai"] = {"provider": provider, "api_key": api_key, "model": model}
                save_config(cfg)
                msg = "AI settings saved."
        elif action == "change_password":
            # Not stripping here either -- same reasoning as first_setup()
            # above: login() checks the raw, unstripped password, so
            # storing a stripped version here would create the exact
            # same "can't log back in" mismatch for anyone whose
            # password has a leading/trailing space.
            pw  = request.form.get("new_password","")
            pw2 = request.form.get("confirm_password","")
            if pw != pw2:
                err = "Passwords don't match."
            else:
                ok, perr = accounts.change_password(session["username"], pw)
                if ok: msg = "Your account password was changed."
                else: err = perr
        elif action == "toggle_direct_mode":
            cfg["direct_mode_enabled"] = request.form.get("direct_mode_enabled") == "on"
            save_config(cfg)
            msg = "Direct answers " + ("enabled." if cfg["direct_mode_enabled"] else "disabled -- everything now goes through AI.")
        elif action == "toggle_ai_punctuation":
            cfg["ai_punctuation_enabled"] = request.form.get("ai_punctuation_enabled") == "on"
            save_config(cfg)
            msg = "AI punctuation/accuracy pass " + ("enabled." if cfg["ai_punctuation_enabled"] else "disabled -- regex-only Urdu punctuation still applies.")
        elif action == "save_gemini_ocr":
            gemini_key = request.form.get("gemini_ocr_api_key", "").strip()
            gemini_model = request.form.get("gemini_ocr_model", "").strip()
            cfg["gemini_ocr"] = {"api_key": gemini_key, "model": gemini_model}
            save_config(cfg)
            msg = "Gemini OCR/translation settings saved." if gemini_key else \
                  "Cleared -- will reuse the main Gemini key above if that's set to Gemini."
        elif action == "analyze_corrections":
            # This route is admin-only (@admin_required above), so
            # scanning every account's chats here is intentional -- not
            # just the admin's own.
            n = chat_engine.analyze_chat_history_for_corrections(username=None, progress_cb=print)
            msg = f"Learned {n} new correction(s) from your past chats." if n else \
                  "No new corrections found in your past chats (already up to date, or none detected)."
        cfg = load_config()
    ai_cfg = cfg.get("ai", {})
    gemini_ocr_cfg = cfg.get("gemini_ocr", {})
    # Deliberately NOT calling any dependency checks here (not even cached
    # ones) -- the page must render instantly regardless. Status dots are
    # fetched asynchronously by the page's own JS after it's already on
    # screen, via /api/dependency_status below.
    return render_template("settings.html", ai_cfg=ai_cfg, gemini_ocr_cfg=gemini_ocr_cfg,
                            message=msg, error=err, current_username=session["username"],
                            other_usernames=[u for u in accounts.list_usernames() if u != session["username"]],
                            corrections_count=len(mem_module.list_corrections()),
                            direct_mode_enabled=cfg.get("direct_mode_enabled", True),
                            ai_punctuation_enabled=cfg.get("ai_punctuation_enabled", True))

@app.route("/api/dependency_status", methods=["GET"])
@login_required
def api_dependency_status():
    """
    Settings loads instantly and fetches this separately, so any
    inherently one-time-slow check (importing sentence_transformers on
    first use, subprocess calls to detect yt-dlp/ffmpeg) never blocks
    the page itself from appearing.
    """
    deps = media_ingest.check_dependencies()
    deps["semantic_search"] = semantic_search.is_available()
    try:
        from core import reranker
        deps["reranker"] = reranker.is_available()
    except ImportError:
        deps["reranker"] = False
    deps["deep_search_fuzzy"] = precise_extract.HAS_RAPIDFUZZ
    return jsonify(deps)

# ── Dashboard ─────────────────────────────────────────────────
def _format_bytes(n: int) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if n < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} {unit}"
        n /= 1024
    return f"{n:.1f} TB"

@app.route("/dashboard")
@login_required
def dashboard():
    col_stats = search_engine.collection_stats()
    mem = mem_module.load()
    stats = {
        "total_documents": sum(col_stats.values()),
        "total_collections": len(col_stats),
        "storage_used": _format_bytes(search_engine.storage_used_bytes()),
        "videos_transcribed": search_engine.count_videos_transcribed(),
        "total_chats": len(chat_store.list_sessions(session["username"])),
        "total_messages": chat_store.total_message_count(),
        "memory_rules": len(mem.get("rules", [])),
        "memory_facts": len(mem.get("facts", {})),
        "total_images": len(images_module.list_images()),
        "collection_breakdown": col_stats,
    }
    return render_template("dashboard.html", stats=stats)

@app.route("/api/backup_download")
@login_required
@admin_required
def backup_download():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, _, files in os.walk(search_engine.COLLECTIONS_DIR):
            for fname in files:
                full = os.path.join(root, fname)
                arcname = os.path.relpath(full, BASE_DIR)
                zf.write(full, arcname)
        for extra in (paths.OCR_STORE_DIR, paths.ROMAN_DIR, paths.BACKUP_DIR, paths.VERSIONS_DIR, paths.RECOVERED_DIR):
            for root, _, files in os.walk(extra):
                for fname in files:
                    full = os.path.join(root, fname)
                    zf.write(full, os.path.relpath(full, BASE_DIR))
        if os.path.exists(catalog.AUTHORS_FILE):
            zf.write(catalog.AUTHORS_FILE, os.path.relpath(catalog.AUTHORS_FILE, BASE_DIR))
        memory_path = paths.MEMORY_FILE
        if os.path.exists(memory_path):
            zf.write(memory_path, "memory.json")
        if os.path.exists(chat_store.DB_PATH):
            zf.write(chat_store.DB_PATH, "recall_data.db")
    buf.seek(0)
    return send_file(buf, mimetype="application/zip", as_attachment=True,
        download_name=f"recall_backup_{datetime.now().strftime('%Y-%m-%d')}.zip")

# ── Gemini API keys (several keys, one model each) ─────────────────
@app.route("/api/gemini_keys", methods=["GET"])
@login_required
@admin_required
def api_gemini_keys():
    return jsonify({"success": True, **gemini_pool.snapshot()})

@app.route("/api/gemini_keys", methods=["POST"])
@login_required
@admin_required
def api_gemini_keys_save():
    data = request.get_json() or {}
    res = gemini_pool.save_from_ui(data.get("rotation", "sequential"), data.get("slots", []))
    recall_logger.info(f"Gemini keys saved by {session['username']}: {res.get('saved')} row(s).")
    return jsonify({**res, **gemini_pool.snapshot()})

@app.route("/api/gemini_models", methods=["POST"])
@login_required
@admin_required
def api_gemini_models():
    d = request.get_json() or {}
    return jsonify(gemini_pool.models_for(d.get("id", ""), d.get("api_key", "")))

@app.route("/api/gemini_test", methods=["POST"])
@login_required
@admin_required
def api_gemini_test():
    d = request.get_json() or {}
    return jsonify(gemini_pool.test_slot(d.get("id", ""), d.get("api_key", ""), d.get("model", "")))

@app.route("/api/gemini_clear_cooldowns", methods=["POST"])
@login_required
@admin_required
def api_gemini_clear():
    gemini_pool.clear_cooldowns()
    return jsonify({"success": True, **gemini_pool.snapshot()})

ocr_jobs.register(app, login_required)
library_routes.register(app, login_required, admin_required)
import_routes.register(app, login_required, admin_required)

# ── Entry point ───────────────────────────────────────────────
def _ask_launch_mode() -> str:
    """
    Asks (once, or every time) how Recall should be opened:
      1 = this computer only (127.0.0.1) -- nothing else on the network can reach it
      2 = network mode -- also reachable from a phone/tablet on the same Wi-Fi, with a QR code
    "Remember my choice" is saved in launch_choice.json; delete that file (or press C at start)
    to be asked again. RECALL_MODE=local|network in the environment skips the question.
    """
    env = os.environ.get("RECALL_MODE", "").strip().lower()
    if env in ("local", "network"):
        return env
    choice_file = paths.LAUNCH_CHOICE_FILE
    saved = None
    try:
        with open(choice_file, "r", encoding="utf-8") as f:
            saved = json.load(f).get("mode")
    except Exception:
        pass
    interactive = sys.stdin is not None and sys.stdin.isatty()
    names = {"local": "this computer only", "network": "network mode (phone/tablet on the same Wi-Fi)"}
    if saved in names:
        print(f"\n  Using your saved choice: {names[saved]}.")
        if interactive and os.name == "nt":
            import msvcrt
            print("  Press C within 5 seconds to choose again...", flush=True)
            t_end = time.time() + 5
            while time.time() < t_end:
                if msvcrt.kbhit() and msvcrt.getwch().lower() == "c":
                    saved = None
                    break
                time.sleep(0.1)
        if saved in names:
            return saved
    if not interactive:
        return "network"          # no keyboard (service / Docker): keep the old behaviour
    print("\n  How do you want to open Recall?\n")
    print("    [1] On this computer only (opens in your browser)")
    print("    [2] Also on my phone/tablet (same Wi-Fi) -- shows a QR code\n")
    while True:
        ans = input("  Type 1 or 2 and press Enter: ").strip()
        if ans in ("1", "2"):
            break
    mode = "local" if ans == "1" else "network"
    rem = input("  Remember my choice for next time? (Y/N): ").strip().lower() == "y"
    if rem:
        try:
            with open(choice_file, "w", encoding="utf-8") as f:
                json.dump({"mode": mode}, f)
            print("  Saved. (Delete launch_choice.json to be asked again.)")
        except Exception as e:
            print(f"  Could not save the choice: {e}")
    return mode


def _pick_port(host: str, wanted: int) -> int:
    for port in range(wanted, wanted + 11):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if probe.connect_ex(("127.0.0.1", port)) != 0:
                return port
        print(f"  Port {port} is already in use (is Recall already running?) -- trying the next one.")
        recall_logger.warning(f"Port {port} is already in use; trying {port + 1}.")
    raise RuntimeError(f"No free port found between {wanted} and {wanted + 10}.")


def main():
        import atexit, signal, webbrowser
        print("\n" + "=" * 60)
        print("  Recall -- Personal Knowledge Base + AI Chat")
        print("=" * 60)

        mode = _ask_launch_mode()
        host = "127.0.0.1" if mode == "local" else "0.0.0.0"
        port = _pick_port(host, int(os.environ.get("RECALL_PORT", "5000")))
        addrs = sysinfo.lan_addresses() if mode == "network" else []

        print(f"\n  Mode:             {'THIS COMPUTER ONLY' if mode == 'local' else 'NETWORK (phone/tablet allowed)'}")
        print(f"  Open in browser:  http://localhost:{port}")
        for a in addrs:
            print(f"  On your network:  http://{a['ip']}:{port}    <- {a['kind']}")
        if mode == "network" and addrs:
            qr = sysinfo.qr_ascii(f"http://{addrs[0]['ip']}:{port}")
            if qr:
                print(f"\n  Scan with your phone (same Wi-Fi) -> http://{addrs[0]['ip']}:{port}\n")
                print(qr)
            else:
                print("  (Install 'qrcode' to also get a QR code here:  uv pip install qrcode)")
        print(f"  Logs:             {LOG_DIR}")
        print("\n  Ctrl+C to stop.")
        print("=" * 60 + "\n")

        recall_logger.info("=" * 60)
        recall_logger.info(f"Recall starting -- mode={mode}, host={host}, port={port}, "
                           f"addresses={[a['ip'] for a in addrs] or 'n/a'}, logs at {LOG_DIR}")
        try:
            sys_lines = sysinfo.system_info_lines(BASE_DIR, chat_engine.load_config())
            for line in sys_lines:                           # the full table goes to the log FILE only
                recall_logger.debug("SYSTEM  " + line)
            info = {l.split()[0]: " ".join(l.split()[1:]) for l in sys_lines}
            recall_logger.info(f"SYSTEM  {info.get('os', '?')} | {info.get('ram_total_gb', '?')} GB RAM | "
                               f"python {info.get('python', '?').split()[0]} | {info.get('app_drive_free_gb', '?')} GB free on this drive "
                               f"(full details are in the log file)")
            for row in gemini_pool.snapshot()["slots"]:
                recall_logger.info(f"GEMINI  key '{row['label']}' {row['key_hint']} model={row['model'] or '(none)'} "
                                   f"status={row['status']} ocr={row['use_ocr']} chat={row['use_chat']}")
            stats = search_engine.collection_stats()
            recall_logger.info(f"DATA    collections={len(stats)}, documents={sum(stats.values())}, "
                               f"images={len(images_module.list_images())}, OCR files remembered={ocr_registry.count()}")
        except Exception as e:
            recall_logger.warning(f"Could not collect startup details: {e}")

        def _on_exit():
            recall_logger.info("Recall stopped (process exiting).")
        atexit.register(_on_exit)
        for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            def _handler(signum, frame, _n=sig_name):
                recall_logger.info(f"Recall received {_n} (stop requested, e.g. Ctrl+C or the window was closed).")
                raise KeyboardInterrupt
            try:
                signal.signal(sig, _handler)
            except Exception:
                pass

        # Start-up work runs in the background so the app opens at once:
        #   1. the Library Catalog is brought up to date (only new / changed documents are read)
        #   2. old text that was replaced or lost is restored (first run only; never deletes anything)
        #   3. Roman Urdu copies are completed in small pieces (Gemini), and the meaning-search model is loaded
        def _startup_pipeline():
            try:
                for line in _LAYOUT_MOVES:
                    recall_logger.info(f"LAYOUT  moved {line}")
                t0 = time.time()
                semantic_search.warm()                    # first, alone: it loads in ~25 s instead of ~170 s
                recall_logger.info(f"SEMANTIC ready ({time.time() - t0:.0f}s)")
                # The guardian: texts you saved are checked against the permanent ledger BEFORE the library is read
                ledger.adopt_existing()
                g = ledger.restore_missing()
                recall_logger.info(f"LEDGER {ledger.stats()['protected']} saved text(s) protected; "
                                   f"{len(g['restored'])} missing text(s) put back")
                t0 = time.time()
                catalog.conn()
                catalog._reload_memory()
                catalog.sync(wait=True)                   # waits if another sync is already running
                st = catalog.status()
                recall_logger.info(f"LIBRARY ready: {st['docs']} documents, {st['units']} passages ({time.time() - t0:.0f}s)")
                res = recovery.reconcile()
                if res["removed"]:
                    recall_logger.info(f"RECOVERY tidy-up: {len(res['removed'])} restored text(s) were duplicates of documents "
                                       f"that are present again and were moved to the trash")
                    catalog.sync()
                if recovery.last_report()["runs"] == 0:
                    res = recovery.run()
                    recall_logger.info(f"RECOVERY first run: {len(res['restored'])} old document(s) brought back, "
                                       f"{res['already_present']} already present")
                roman_store.audit_legacy()
                roman_store.start_worker()                # idle: Gemini is used only when you press Start
            except Exception as e:
                recall_logger.error(f"Start-up pipeline failed: {type(e).__name__}: {e}", exc_info=True)
        threading.Thread(target=_startup_pipeline, name="startup-pipeline", daemon=True).start()

        if os.environ.get("RECALL_NO_BROWSER") != "1" and sys.stdin is not None and sys.stdin.isatty():
            threading.Timer(2.5, lambda: webbrowser.open(f"http://localhost:{port}")).start()

        try:
            from waitress import serve
            recall_logger.info(f"Running via waitress on {host}:{port}.")
            serve(app, host=host, port=port, threads=16, connection_limit=200, channel_timeout=300, cleanup_interval=15)
        except ImportError:
            print("  waitress not installed -- falling back to Flask's dev server.")
            recall_logger.warning("waitress not installed -- running Flask's dev server instead.")
            app.run(host=host, port=port, debug=False)
        except KeyboardInterrupt:
            recall_logger.info("Recall stopped by the user (Ctrl+C).")
        except Exception:
            recall_logger.critical("Recall crashed while serving:\n" + _traceback.format_exc())
            raise


if __name__ == "__main__":
    main()
