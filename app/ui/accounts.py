"""
accounts.py -- per-person login accounts, so sharing a public Recall
link (LocalTunnel/Coolify) no longer means a stranger who opens it sees
your chats. Anyone opening the link now has to log into their OWN
account (or create one) rather than sharing the previous single
app-wide password.

Deliberately a flat JSON file, not a database table -- there will
realistically be a handful of accounts (you, maybe a couple of people
you've shared the link with), and this keeps it simple to read/back up/
hand-edit if ever needed, consistent with config.json/memory.json.
"""
import os
import json
import hashlib
import secrets
from datetime import datetime
from typing import Optional, Tuple, List

from utils import paths
BASE_DIR = paths.ROOT
ACCOUNTS_FILE = paths.ACCOUNTS_FILE


def _load() -> dict:
    if not os.path.exists(ACCOUNTS_FILE):
        return {}
    try:
        with open(ACCOUNTS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save(data: dict) -> None:
    with open(ACCOUNTS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def _hash(password: str, salt: str) -> str:
    return hashlib.sha256((salt + password).encode("utf-8")).hexdigest()


def _normalize(username: str) -> str:
    return username.strip().lower()


def has_any_account() -> bool:
    return bool(_load())


def account_exists(username: str) -> bool:
    return _normalize(username) in _load()


def list_usernames() -> List[str]:
    return sorted(_load().keys())


def create_account(username: str, password: str) -> Tuple[bool, Optional[str]]:
    username = _normalize(username)
    if not username or not password:
        return False, "Username and password are both required."
    if len(username) < 3:
        return False, "Username must be at least 3 characters."
    if not all(c.isalnum() or c in "_-." for c in username):
        return False, "Username can only contain letters, numbers, _ . -"
    if len(password) < 4:
        return False, "Password must be at least 4 characters."

    accounts = _load()
    if username in accounts:
        return False, "That username is already taken."

    is_first = len(accounts) == 0
    salt = secrets.token_hex(16)
    accounts[username] = {
        "password_hash": _hash(password, salt),
        "salt": salt,
        "created_at": datetime.now().isoformat(),
        "is_first_account": is_first,
    }
    _save(accounts)
    return True, None


def verify_login(username: str, password: str) -> bool:
    username = _normalize(username)
    entry = _load().get(username)
    if not entry:
        return False
    return _hash(password, entry["salt"]) == entry["password_hash"]


def change_password(username: str, new_password: str) -> Tuple[bool, Optional[str]]:
    username = _normalize(username)
    if len(new_password) < 4:
        return False, "Password must be at least 4 characters."
    accounts = _load()
    if username not in accounts:
        return False, "Account not found."
    salt = secrets.token_hex(16)
    accounts[username]["password_hash"] = _hash(new_password, salt)
    accounts[username]["salt"] = salt
    _save(accounts)
    return True, None


def get_first_account() -> Optional[str]:
    """
    The account that pre-existing chat history (from before this
    upgrade, when Recall had one shared password and no per-user
    separation) gets attributed to, so upgrading never loses anyone's
    chat history -- it all becomes visible to whoever creates the
    first account after the upgrade.
    """
    accounts = _load()
    for uname, entry in accounts.items():
        if entry.get("is_first_account"):
            return uname
    if not accounts:
        return None
    # Fallback (the flag is missing entirely, e.g. a hand-edited file):
    # earliest created_at, NOT alphabetical -- list_usernames() sorts
    # alphabetically for display purposes, which is the wrong ordering
    # for "who was actually here first".
    return min(accounts.items(), key=lambda kv: kv[1].get("created_at", ""))[0]


def is_admin(username: str) -> bool:
    """
    The account created FIRST is the admin -- the one who set up
    Recall in the first place. Everyone else can add content (upload
    files, add text, add images, chat) but can't touch anything that
    affects the whole shared install: Settings (AI keys, model
    switching, punctuation/OCR config), memory (rules/facts/learned
    corrections), or the full backup download. Their own chats and
    their own vault stay private either way -- this is about
    protecting the SHARED parts of the install, not about hiding
    anyone's personal data from them.
    """
    username = _normalize(username)
    accounts = _load()
    entry = accounts.get(username)
    if not entry:
        return False
    if entry.get("is_first_account"):
        return True
    # Safety net: if no account has the flag set at all (e.g. accounts.json
    # was hand-edited), fall back to get_first_account() rather than
    # leaving nobody able to reach admin-only settings at all.
    if not any(e.get("is_first_account") for e in accounts.values()):
        return username == get_first_account()
    return False
