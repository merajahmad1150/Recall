"""run.py -- starts Recall (this is what Recall.bat runs).  Code lives in the packages next to this file:
core/ (library engine), ai/ (Gemini + chat), ocr/, ingest/ (website / Drive / files), ui/ (web app), utils/."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ui import server  # noqa: E402

if __name__ == "__main__":
    server.main()
