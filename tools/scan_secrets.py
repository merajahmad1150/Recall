#!/usr/bin/env python3
"""
scan_secrets.py -- looks for secrets and personal data BEFORE anything is published.

  python tools/scan_secrets.py            scan every file git would commit (respects .gitignore)
  python tools/scan_secrets.py --all      scan every file in the folder, ignoring .gitignore (a full audit)
  python tools/scan_secrets.py --staged   only what is staged for the next commit (used by the git hook)

Prints  file:line  for every match, never the secret itself (only its first characters), and exits with
code 1 when something serious is found, so publish scripts stop. Needs only Python.
"""
import os
import re
import sys
import subprocess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", "node_modules", "models", "data", "logs", "_old_layout_backup", ".uv-cache"}
TEXT_EXT = {".py", ".md", ".txt", ".json", ".toml", ".yml", ".yaml", ".ini", ".cfg", ".bat", ".ps1", ".html", ".js",
            ".css", ".env", ".example", ".sh", ".gitignore", ".csv"}
MAX_FILE = 2_000_000

# (name, regex, severity)   HIGH stops the publish; WARN is reported
PATTERNS = [
    ("Google / Gemini API key", re.compile(r"AIza[0-9A-Za-z_\-]{35}"), "HIGH"),
    ("Groq API key", re.compile(r"gsk_[0-9A-Za-z]{30,}"), "HIGH"),
    ("OpenAI-style key", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}"), "HIGH"),
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}"), "HIGH"),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "HIGH"),
    ("Private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"), "HIGH"),
    ("Slack / Discord token", re.compile(r"\b(?:xox[abprs]-[A-Za-z0-9-]{10,}|[MN][A-Za-z\d]{23}\.[\w-]{6}\.[\w-]{27})"), "HIGH"),
    ("Password hash / salt stored in a file", re.compile(r"[\"'](?:app_password_hash|password_hash|secret_key)[\"']\s*:\s*[\"'][0-9a-f]{24,}"), "HIGH"),
    ("Hard-coded key / token / password assignment",
     re.compile(r"(?i)\b(?:api[_-]?key|secret|token|passwd|password)\b\s*[:=]\s*[\"'][A-Za-z0-9_\-/+=]{16,}[\"']"), "HIGH"),
    ("E-mail address", re.compile(r"\b[A-Za-z0-9._%+-]+@(?!example\.|users\.noreply\.github\.com)[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "WARN"),
    ("Absolute Windows user path", re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9._ -]+\\"), "WARN"),
    ("Absolute drive path (personal library?)", re.compile(r"\b[D-Z]:\\(?!Tools\\Recall|Tools\\<)[A-Za-z0-9._ \\-]{3,}"), "WARN"),
    ("Phone number", re.compile(r"(?<!\d)\+?\d{2}[\s-]?\d{5}[\s-]?\d{5}(?!\d)"), "WARN"),
    ("Local IP address", re.compile(r"\b(?:192\.168|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])|10\.\d{1,3})\.\d{1,3}\.\d{1,3}\b"), "WARN"),
]
# personal / religious names that must not be in the code base (add your own lines to tools/personal_terms.txt)
PERSONAL_TERMS = []
_terms_file = os.path.join(ROOT, "tools", "personal_terms.txt")
if os.path.exists(_terms_file):
    for ln in open(_terms_file, encoding="utf-8"):
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            PERSONAL_TERMS.append(ln)

BLOCK_EXT = {".mp4", ".mov", ".mkv", ".avi", ".wav", ".mp3", ".m4a", ".flac", ".pt", ".pth", ".ckpt", ".safetensors",
             ".onnx", ".bin", ".gguf", ".pem", ".key", ".pfx", ".db", ".sqlite", ".zip", ".7z", ".rar", ".jpg", ".jpeg", ".png"}
BLOCK_NAMES = {".env", "config.json", "accounts.json", "memory.json", "credentials.json", "config.local.json",
               "gemini_pool_state.json", "launch_choice.json", "ocr_registry.json", "doc_authors.json"}
ALLOW_BLOCK = {"logo.png", "favicon.png"}


def candidate_files(mode: str):
    def git(*a):
        return subprocess.run(["git", "-C", ROOT] + list(a), capture_output=True, text=True)
    if mode != "all" and os.path.isdir(os.path.join(ROOT, ".git")):
        args = ["diff", "--cached", "--name-only", "-z"] if mode == "staged" else ["ls-files", "-z", "--cached", "--others", "--exclude-standard"]
        r = git(*args)
        if r.returncode == 0:
            for p in r.stdout.split("\0"):
                if p:
                    yield p.replace("/", os.sep)
            return
    for dp, dn, fns in os.walk(ROOT):
        dn[:] = [d for d in dn if d not in SKIP_DIRS] if mode != "all" else [d for d in dn if d not in {".git", ".venv", "venv", "__pycache__"}]
        for fn in fns:
            yield os.path.relpath(os.path.join(dp, fn), ROOT)


def main() -> int:
    mode = "all" if "--all" in sys.argv else "staged" if "--staged" in sys.argv else "tracked"
    findings, blocked, n = [], [], 0
    for rel in sorted(set(candidate_files(mode))):
        full = os.path.join(ROOT, rel)
        if not os.path.isfile(full):
            continue
        n += 1
        base, ext = os.path.basename(rel).lower(), os.path.splitext(rel)[1].lower()
        if base in BLOCK_NAMES or (ext in BLOCK_EXT and base not in ALLOW_BLOCK):
            blocked.append(rel)
            continue
        if ext not in TEXT_EXT and base not in {".gitignore", ".env.example"}:
            continue
        try:
            if os.path.getsize(full) > MAX_FILE:
                blocked.append(rel + "  (larger than 2 MB)")
                continue
            lines = open(full, "r", encoding="utf-8", errors="ignore").read().split("\n")
        except OSError:
            continue
        for i, line in enumerate(lines, 1):
            if "scan:ignore" in line:
                continue
            for name, rx, sev in PATTERNS:
                m = rx.search(line)
                if m:
                    if name.startswith("Hard-coded") and re.search(r"(?i)your[_-]|example|placeholder|xxxx|<.*>|changeme|\.\.\.", m.group(0)):
                        continue
                    findings.append((sev, rel, i, name, m.group(0)[:6] + "…"))
            low = line.lower()
            for term in PERSONAL_TERMS:
                if term.lower() in low:
                    findings.append(("HIGH", rel, i, f"personal term '{term}'", term[:3] + "…"))
    print(f"Scanned {n} file(s) ({mode}).")
    high = 0
    for sev, rel, i, name, hint in findings:
        print(f"  [{sev}] {rel}:{i}  {name}  ({hint})")
        high += sev == "HIGH"
    for b in blocked:
        print(f"  [HIGH] {b}  -- file type or name that must never be committed")
        high += 1
    warn = len(findings) - sum(1 for f in findings if f[0] == "HIGH")
    print(f"Result: {high} serious, {warn} warning(s).")
    return 1 if high else 0


if __name__ == "__main__":
    sys.exit(main())
