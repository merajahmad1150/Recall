"""chats.py -- persistent chat sessions stored in SQLite, scoped per account."""
import os, sqlite3, json
from datetime import datetime
from typing import List, Dict, Optional

from utils import paths
DB_PATH  = paths.CHAT_DB

def _conn():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""CREATE TABLE IF NOT EXISTS chat_sessions (
        id TEXT PRIMARY KEY, title TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        username TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS chat_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
        role TEXT NOT NULL, content TEXT NOT NULL, meta TEXT, created_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_session ON chat_messages(session_id)")
    # Migration for databases created before per-account chat isolation
    # existed: add the username column if it's missing. SQLite has no
    # "ADD COLUMN IF NOT EXISTS", so this just tries and ignores the
    # "duplicate column" error on every subsequent connection.
    try:
        conn.execute("ALTER TABLE chat_sessions ADD COLUMN username TEXT")
    except sqlite3.OperationalError:
        pass
    conn.commit()
    return conn

def _new_id() -> str:
    import uuid
    return uuid.uuid4().hex[:12]

def claim_orphan_sessions(username: str) -> int:
    """
    One-time migration helper: chat sessions created before per-account
    login existed have no owner (username IS NULL). Called once, when
    the FIRST account after this upgrade is created, so upgrading never
    silently loses access to chat history that already existed.
    Returns how many sessions were claimed.
    """
    conn = _conn()
    cur = conn.execute("UPDATE chat_sessions SET username = ? WHERE username IS NULL", (username,))
    conn.commit()
    n = cur.rowcount
    conn.close()
    return n

def get_session_owner(session_id: str) -> Optional[str]:
    conn = _conn()
    row = conn.execute("SELECT username FROM chat_sessions WHERE id = ?", (session_id,)).fetchone()
    conn.close()
    return row[0] if row else None

def create_session(username: str, title: str = "New Chat") -> str:
    sid = _new_id(); now = datetime.now().isoformat()
    conn = _conn()
    conn.execute("INSERT INTO chat_sessions (id, title, created_at, updated_at, username) VALUES (?, ?, ?, ?, ?)",
                 (sid, title, now, now, username))
    conn.commit(); conn.close()
    return sid

def list_sessions(username: str) -> List[Dict]:
    conn = _conn()
    rows = conn.execute(
        "SELECT id, title, created_at, updated_at FROM chat_sessions WHERE username = ? ORDER BY updated_at DESC",
        (username,)).fetchall()
    conn.close()
    return [{"id": r[0], "title": r[1], "created_at": r[2], "updated_at": r[3]} for r in rows]

def get_messages(session_id: str) -> List[Dict]:
    conn = _conn()
    rows = conn.execute("SELECT role, content, meta, created_at, id FROM chat_messages WHERE session_id = ? ORDER BY id ASC", (session_id,)).fetchall()
    conn.close()
    result = []
    for r in rows:
        try:
            meta = json.loads(r[2]) if r[2] else {}
        except Exception:
            meta = {}
        result.append({"role": r[0], "content": r[1], "meta": meta, "created_at": r[3], "id": r[4]})
    return result


def get_messages_after(session_id: str, after_id: int) -> List[Dict]:
    return [m for m in get_messages(session_id) if m["id"] > after_id]


def last_message_id(session_id: str) -> int:
    conn = _conn()
    row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM chat_messages WHERE session_id = ?", (session_id,)).fetchone()
    conn.close()
    return row[0] if row else 0

def add_message(session_id: str, role: str, content: str, meta: Optional[dict] = None) -> int:
    now = datetime.now().isoformat(timespec="seconds")
    conn = _conn()
    cur = conn.execute("INSERT INTO chat_messages (session_id, role, content, meta, created_at) VALUES (?, ?, ?, ?, ?)",
                       (session_id, role, content, json.dumps(meta or {}, ensure_ascii=False), now))
    conn.execute("UPDATE chat_sessions SET updated_at = ? WHERE id = ?", (now, session_id))
    conn.commit()
    mid = cur.lastrowid
    conn.close()
    return mid

def rename_session(session_id: str, new_title: str) -> None:
    conn = _conn()
    conn.execute("UPDATE chat_sessions SET title = ? WHERE id = ?", (new_title, session_id))
    conn.commit(); conn.close()

def delete_session(session_id: str) -> None:
    conn = _conn()
    conn.execute("DELETE FROM chat_messages WHERE session_id = ?", (session_id,))
    conn.execute("DELETE FROM chat_sessions WHERE id = ?", (session_id,))
    conn.commit(); conn.close()

def cleanup_empty_new_chats(username: str, keep_hours: float = 24.0) -> None:
    """Removes only EMPTY 'New Chat' sessions that are older than a day. The old version deleted every empty
    one immediately -- including a chat whose first question was still being answered (messages used to be
    saved only after the answer), which made a phone chat vanish if the page reloaded in the meantime."""
    from datetime import timedelta
    limit = (datetime.now() - timedelta(hours=keep_hours)).isoformat()
    conn = _conn()
    rows = conn.execute("SELECT id FROM chat_sessions WHERE title = 'New Chat' AND username = ? AND created_at < ?",
                        (username, limit)).fetchall()
    for (sid,) in rows:
        count = conn.execute("SELECT COUNT(*) FROM chat_messages WHERE session_id = ?", (sid,)).fetchone()[0]
        if count == 0:
            conn.execute("DELETE FROM chat_sessions WHERE id = ?", (sid,))
    conn.commit()
    conn.close()

def total_message_count() -> int:
    conn = _conn()
    row = conn.execute("SELECT COUNT(*) FROM chat_messages").fetchone()
    conn.close()
    return row[0] if row else 0

def auto_title_from_message(message: str) -> str:
    title = message.strip().split("\n")[0]
    if len(title) > 45:
        title = title[:45].rsplit(" ", 1)[0] + "..."
    return title or "New Chat"

def get_or_create_latest(username: str, session_id_hint: Optional[str] = None) -> str:
    if session_id_hint and get_session_owner(session_id_hint) == username:
        return session_id_hint
    sessions = list_sessions(username)
    if sessions:
        return sessions[0]["id"]
    return create_session(username)
