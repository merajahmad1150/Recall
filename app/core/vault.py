"""vault.py -- AES-encrypted credential storage, one vault PER ACCOUNT.

Each account gets its own vault file and master-password hash, keyed
by username -- account A's vault password never unlocks account B's
vault, and neither the file path nor the encrypted contents are
shared. Usernames are already restricted to safe filesystem characters
(letters/digits/_/-/.) by accounts.py's validation, so they're used
directly in the filename with no further sanitizing needed.
"""
import os, json, base64, hashlib
from typing import Optional, List, Dict

from utils import paths
VAULT_DIR = os.path.join(paths.COLLECTIONS_DIR, "credentials")

try:
    from cryptography.fernet import Fernet, InvalidToken
    HAS_CRYPTO = True
except ImportError:
    HAS_CRYPTO = False


def _vault_file(username: str) -> str:
    return os.path.join(VAULT_DIR, f"{username.strip().lower()}.vault.enc")

def _hash_file(username: str) -> str:
    return os.path.join(VAULT_DIR, f"{username.strip().lower()}.master.hash")

def _hash(pw): return hashlib.sha256(pw.encode()).hexdigest()
def _key(pw):  return base64.urlsafe_b64encode(hashlib.sha256(pw.encode()).digest())

def vault_exists(username: str) -> bool:
    return os.path.exists(_hash_file(username))

def check_password(username: str, pw: str) -> bool:
    if not vault_exists(username): return False
    with open(_hash_file(username)) as f:
        return f.read().strip() == _hash(pw)

def set_master_password(username: str, pw: str) -> bool:
    if vault_exists(username): return False
    os.makedirs(VAULT_DIR, exist_ok=True)
    with open(_hash_file(username), "w") as f:
        f.write(_hash(pw))
    _save(username, {}, pw); return True

def change_master_password(username: str, old_pw: str, new_pw: str) -> bool:
    """Re-encrypts this account's stored credentials under a new vault password."""
    if not check_password(username, old_pw):
        return False
    data = _load(username, old_pw)
    if data is None:
        return False
    with open(_hash_file(username), "w") as f:
        f.write(_hash(new_pw))
    return _save(username, data, new_pw)

def _load(username: str, pw: str):
    vault_file = _vault_file(username)
    if not HAS_CRYPTO or not os.path.exists(vault_file): return {}
    try:
        with open(vault_file, "rb") as f:
            encrypted = f.read()
        return json.loads(Fernet(_key(pw)).decrypt(encrypted).decode())
    except InvalidToken: return None
    except: return {}

def _save(username: str, data, pw) -> bool:
    if not HAS_CRYPTO: return False
    os.makedirs(VAULT_DIR, exist_ok=True)
    with open(_vault_file(username), "wb") as f:
        f.write(Fernet(_key(pw)).encrypt(json.dumps(data, ensure_ascii=False).encode()))
    return True

def add_credential(username: str, name, value, note, pw) -> bool:
    d = _load(username, pw)
    if d is None: return False
    d[name.lower()] = {"name": name, "value": value, "note": note}
    return _save(username, d, pw)

def search_credentials(username: str, query, pw) -> List[Dict]:
    d = _load(username, pw)
    if not d: return []
    q = query.lower()
    return [v for k, v in d.items() if q in k or q in v.get("note", "").lower()]

def delete_credential(username: str, name, pw) -> bool:
    d = _load(username, pw)
    if d is None or name.lower() not in d: return False
    del d[name.lower()]; return _save(username, d, pw)

def list_credentials(username: str, pw) -> List[str]:
    d = _load(username, pw)
    return sorted(d.keys()) if d else []
