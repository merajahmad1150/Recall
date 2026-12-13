"""check_install.py -- tells which Python packages Recall can import. Exit code 1 only if a CORE package is missing."""
import importlib
import importlib.metadata as md
import os
import sys
import warnings

warnings.filterwarnings("ignore")

CORE = ["flask", "waitress", "requests", "bs4", "rapidfuzz", "numpy", "cryptography", "pdfplumber", "fitz", "PIL",
        "gdown", "psutil", "qrcode"]
OPTIONAL = {"ddgs": "web search in chat", "sentence_transformers": "meaning / cross-language search",
            "torch": "needed by the meaning search", "faster_whisper": "audio / video transcription",
            "yt_dlp": "YouTube / link import", "pytesseract": "fallback OCR", "pdf2image": "fallback OCR"}


def check(name):
    try:
        importlib.import_module(name)
        dist = {"bs4": "beautifulsoup4", "fitz": "PyMuPDF", "PIL": "Pillow", "faster_whisper": "faster-whisper",
                "sentence_transformers": "sentence-transformers", "yt_dlp": "yt-dlp"}.get(name, name)
        try:
            return True, md.version(dist)
        except Exception:
            return True, ""
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:80]}"


bad = 0
print(f"Python {sys.version.split()[0]} at {sys.executable}")
for n in CORE:
    ok, v = check(n)
    print(f"  {'OK     ' if ok else 'MISSING'} {n:22s} {v}")
    bad += 0 if ok else 1
for n, why in OPTIONAL.items():
    ok, v = check(n)
    print(f"  {'OK     ' if ok else 'optional-missing'} {n:22s} {v if ok else why}")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))
try:
    import compileall
    ok = compileall.compile_dir(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"), quiet=1)
    print(f"  {'OK     ' if ok else 'PROBLEM'} Recall's own code compiles")
    bad += 0 if ok else 1
except Exception as e:
    print("  PROBLEM compiling Recall's code:", e)
    bad += 1
sys.exit(1 if bad else 0)
