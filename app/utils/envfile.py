"""envfile.py -- reads the optional  .env  file in the Recall folder (never committed to GitHub).

Lines look like  NAME=value  ('#' starts a comment). Values already present in the real environment win.
Used for keys / settings you prefer to keep out of data\\config.json:
    GEMINI_API_KEYS   one or more Gemini keys, separated by commas
    GEMINI_MODEL      model used for those keys (default gemini-2.5-flash-lite)
    GROQ_API_KEY      Groq key (chat provider) and GROQ_MODEL
    RECALL_PORT, RECALL_DEVELOPER_NAME, RECALL_DEVELOPER_CONTACT
"""
import os


def load(path: str) -> int:
    n = 0
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                if k and k not in os.environ and v and not v.lower().startswith(("your_", "paste_")):
                    os.environ[k] = v
                    n += 1
    except OSError:
        pass
    return n
