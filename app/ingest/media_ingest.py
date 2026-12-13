"""
media_ingest.py -- turns YouTube/Instagram/TikTok/Facebook/Google Drive
links, local videos/audio, and local files/folders into permanently
searchable text, with metadata preserved for citation lookups.
"""

import os, re, subprocess, tempfile, shutil, json
from utils.util_names import ascii_filename
from datetime import datetime
from typing import Optional, Dict, List, Tuple

from utils import paths
BASE_DIR = paths.ROOT
COLLECTIONS_DIR = paths.COLLECTIONS_DIR
TEMP_DIR = paths.TEMP_DIR

VIDEO_EXTENSIONS = (".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v")
AUDIO_EXTENSIONS = (".mp3", ".wav", ".m4a", ".flac", ".aac", ".ogg")

LINK_PATTERNS = [
    "youtube.com", "youtu.be", "instagram.com", "tiktok.com",
    "facebook.com", "fb.watch", "twitter.com", "x.com", "vimeo.com",
]

WHISPER_MODEL_SIZE = "large-v3"
WHISPER_COMPUTE_TYPE = "int8_float32"
LOW_CONFIDENCE_THRESHOLD = -0.6

LANGUAGE_CODES = {"auto": None, "urdu": "ur", "english": "en", "hindi": "hi", "arabic": "ar"}


def _safe_filename(title: str, max_len: int = 60) -> str:
    import hashlib, unicodedata
    if not title:
        title = "untitled"
    normalized = unicodedata.normalize("NFKD", title)
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii").strip()
    if len(ascii_only) < max(3, len(title) // 4):
        h = hashlib.sha1(title.encode("utf-8")).hexdigest()[:10]
        return f"item_{h}"
    cleaned = re.sub(r"[^A-Za-z0-9 _-]", "", ascii_only)
    cleaned = re.sub(r"\s+", "_", cleaned).strip("_")
    return cleaned[:max_len] if cleaned else "untitled"


def is_supported_link(url: str) -> bool:
    return any(p in url.lower() for p in LINK_PATTERNS)

def is_google_drive_link(url: str) -> bool:
    return "drive.google.com" in url.lower()

def is_playlist_link(url: str) -> bool:
    ul = url.lower()
    return ("list=" in ul or "/playlist" in ul) and "watch?v=" not in ul

def _yt_dlp_available() -> bool:
    return shutil.which("yt-dlp") is not None

def _ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None

def _whisper_available() -> bool:
    try:
        import faster_whisper  # noqa
        return True
    except ImportError:
        return False

def _gdown_available() -> bool:
    try:
        import gdown  # noqa
        return True
    except ImportError:
        return False


_dep_cache: Dict[str, bool] = {}

def check_dependencies() -> Dict[str, bool]:
    """
    Cached the same way as semantic_search.is_available() -- checking
    yt-dlp/ffmpeg (subprocess calls) and importing faster_whisper/gdown
    on every single page load was part of why Settings felt slow.
    Binaries/libraries don't change during a running server, so this
    only needs to be computed once.
    """
    global _dep_cache
    if _dep_cache:
        return _dep_cache
    _dep_cache = {
        "yt_dlp": _yt_dlp_available(),
        "ffmpeg": _ffmpeg_available(),
        "whisper": _whisper_available(),
        "gdown": _gdown_available(),
    }
    return _dep_cache


def _write_metadata(collection: str, safe_name: str, title: str, source_url: str,
                     source_type: str, language: Optional[str] = None,
                     has_translation: bool = False) -> None:
    meta = {
        "title": title, "source_url": source_url, "source_type": source_type,
        "language": language, "has_translation": has_translation,
        "saved_at": datetime.now().isoformat(),
    }
    meta_path = os.path.join(COLLECTIONS_DIR, collection, f"{safe_name}.meta.json")
    try:
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _detect_source_type(url: str) -> str:
    ul = url.lower()
    if "youtube.com" in ul or "youtu.be" in ul: return "youtube"
    if "instagram.com" in ul: return "instagram"
    if "tiktok.com" in ul: return "tiktok"
    if "facebook.com" in ul or "fb.watch" in ul: return "facebook"
    if "twitter.com" in ul or "x.com" in ul: return "twitter"
    if "vimeo.com" in ul: return "vimeo"
    if "drive.google.com" in ul: return "google_drive"
    return "web"


def _get_video_metadata(url: str) -> dict:
    result = subprocess.run(
        ["yt-dlp", "--dump-json", "--no-playlist", url],
        capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Could not read link info: {result.stderr.strip()[:300]}")
    return json.loads(result.stdout)


def get_playlist_video_urls(playlist_url: str) -> List[str]:
    result = subprocess.run(
        ["yt-dlp", "--flat-playlist", "--print", "url", playlist_url],
        capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=90,
    )
    return [ln.strip() for ln in result.stdout.splitlines() if ln.strip().startswith("http")]


def _download_captions(url: str, safe_name: str, work_dir: str) -> Optional[str]:
    output_template = os.path.join(work_dir, f"{safe_name}.%(ext)s")
    cmd = ["yt-dlp", "--no-playlist", "--skip-download", "--write-sub", "--write-auto-sub",
           "--sub-lang", "ur.*,en.*,hi.*,ar.*", "--convert-subs", "srt", "-o", output_template, url]
    subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=90)
    for fname in os.listdir(work_dir):
        if fname.startswith(safe_name) and fname.endswith(".srt"):
            return os.path.join(work_dir, fname)
    return None


def _download_audio(url: str, safe_name: str, work_dir: str) -> str:
    output_path = os.path.join(work_dir, f"{safe_name}.wav")
    cmd = ["yt-dlp", "--no-playlist", "-f", "bestaudio", "--extract-audio", "--audio-format", "wav",
           "-o", output_path, url]
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=1200)
    if result.returncode != 0 or not os.path.exists(output_path):
        raise RuntimeError(f"Audio download failed: {result.stderr.strip()[:300]}")
    return output_path


def _normalize_urdu_punctuation(text: str) -> str:
    # Urdu marks are written as \u escapes (Roman/ASCII source) to avoid right-to-left editor problems:
    # AR_COMMA = Arabic comma (U+060C), URDU_STOP = Urdu full stop (U+06D4).
    if not text:
        return text
    AR_COMMA, URDU_STOP = "\u060c", "\u06d4"
    urdu_range = r"\u0600-\u06FF"
    text = re.sub(rf"([{urdu_range}])\s*,\s*", lambda m: m.group(1) + AR_COMMA + " ", text)
    text = re.sub(rf"([{urdu_range}])\s*\.\s*(?!\d)", lambda m: m.group(1) + URDU_STOP + " ", text)
    text = re.sub(rf"\s+{AR_COMMA}", AR_COMMA, text)
    text = re.sub(rf"{AR_COMMA}(?!\s|$)", AR_COMMA + " ", text)
    text = re.sub(rf"\s+{URDU_STOP}", URDU_STOP, text)
    text = re.sub(rf"{URDU_STOP}(?!\s|$)", URDU_STOP + " ", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text.strip()


def _ai_refine_punctuation(text: str, language: Optional[str] = None, progress_cb=None) -> str:
    """
    Extra accuracy pass ON TOP of the regex-based Urdu punctuation
    normalizer: asks the configured AI model (Groq / Anthropic /
    Gemini -- whichever is set in Settings) to correct commas, full
    stops, question marks, exclamation marks, and quotation marks
    throughout the transcript, for ANY language (Urdu, Hindi, English,
    or otherwise) -- without changing a single word of the actual
    wording. Controlled by the "AI punctuation pass" toggle in
    Settings (on by default). Silently returns the text unchanged if
    no AI key is configured or the toggle is off, so a transcript-only
    setup with no AI key still works exactly as before.
    """
    def report(msg):
        if progress_cb:
            progress_cb(msg)

    if not text or not text.strip():
        return text
    try:
        from ai import chat_engine
        cfg = chat_engine.load_config()
        if not cfg.get("ai_punctuation_enabled", True):
            return text
        if not cfg.get("ai", {}).get("api_key"):
            return text
    except Exception:
        return text

    report("Running AI punctuation/accuracy pass (commas, full stops, quotes)...")
    max_chars = 6000
    chunks = [text[i:i + max_chars] for i in range(0, len(text), max_chars)] or [text]
    fixed_parts = []
    for idx, chunk in enumerate(chunks, start=1):
        if len(chunks) > 1:
            report(f"Punctuation pass: chunk {idx}/{len(chunks)}...")
        messages = [
            {"role": "system", "content": (
                "You correct punctuation ONLY: commas, full stops, question marks, "
                "exclamation marks, and quotation marks -- appropriate to whatever "
                "language the text is in (Urdu, Hindi, English, or any other). Do NOT "
                "change, add, remove, reorder, or translate a single word. Do NOT add "
                "any commentary or notes. Return ONLY the corrected text, nothing else."
            )},
            {"role": "user", "content": chunk},
        ]
        try:
            fixed = chat_engine.call_ai(messages)
            # Sanity guard: if the reply's length is wildly different from
            # the original (the model hallucinated, translated, summarized,
            # or refused), keep the original chunk rather than risk
            # silently altered transcript content.
            if fixed and not fixed.startswith("⚠️") and abs(len(fixed) - len(chunk)) < max(20, len(chunk) * 0.15):
                fixed_parts.append(fixed)
            else:
                fixed_parts.append(chunk)
        except Exception:
            fixed_parts.append(chunk)
    return "".join(fixed_parts)


def _transcribe_audio(audio_path: str, language: Optional[str] = None, progress_cb=None) -> Tuple[str, Optional[str]]:
    from faster_whisper import WhisperModel
    model = WhisperModel(WHISPER_MODEL_SIZE, compute_type=WHISPER_COMPUTE_TYPE)
    segments, info = model.transcribe(
        audio_path, language=language, beam_size=5, best_of=5,
        vad_filter=True, condition_on_previous_text=True,
    )
    pieces = []
    for seg in segments:
        text = seg.text.strip()
        if not text:
            continue
        if seg.avg_logprob < LOW_CONFIDENCE_THRESHOLD:
            text = f"[low confidence] {text}"
        pieces.append(text)
    full_text = " ".join(pieces)
    detected_language = language or getattr(info, "language", None)
    if detected_language == "ur":
        full_text = _normalize_urdu_punctuation(full_text)
    full_text = _ai_refine_punctuation(full_text, detected_language, progress_cb=progress_cb)
    return full_text, detected_language


def _translate_to_english(urdu_text: str, progress_cb=None) -> Optional[str]:
    def report(msg):
        if progress_cb: progress_cb(msg)
    if not urdu_text.strip():
        return None
    try:
        from ai import chat_engine
        cfg = chat_engine.get_ai_config()
        if not cfg.get("api_key"):
            return None
        report("Translating to English for a bilingual copy...")
        max_chars = 6000
        chunks = [urdu_text[i:i + max_chars] for i in range(0, len(urdu_text), max_chars)] or [urdu_text]
        translated_parts = []
        for chunk in chunks:
            messages = [
                {"role": "system", "content":
                    "You are a professional Urdu-to-English translator. Translate the given "
                    "Urdu text into natural, accurate English, preserving meaning and tone. "
                    "Output ONLY the translation."},
                {"role": "user", "content": chunk},
            ]
            translated_parts.append(chat_engine.call_ai(messages))
        return " ".join(translated_parts)
    except Exception:
        return None


def _srt_to_text(srt_path: str) -> str:
    lines = []
    with open(srt_path, "r", encoding="utf-8", errors="ignore") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.isdigit() or "-->" in line:
                continue
            lines.append(line)
    return " ".join(lines)


def ingest_link(url: str, collection: str, language: Optional[str] = None, progress_cb=None) -> Dict:
    def report(msg):
        if progress_cb: progress_cb(msg)
    os.makedirs(TEMP_DIR, exist_ok=True)
    os.makedirs(os.path.join(COLLECTIONS_DIR, collection), exist_ok=True)
    if not _yt_dlp_available():
        return {"success": False, "error": "yt-dlp is not installed. Run: pip install yt-dlp"}
    try:
        report("Reading link info...")
        meta = _get_video_metadata(url)
        title = meta.get("title", "untitled")
        safe_name = _safe_filename(title)
        report(f"Found: {title}")
        work_dir = tempfile.mkdtemp(dir=TEMP_DIR)
        try:
            used_captions = False
            detected_lang = language
            report("Checking for existing captions...")
            srt_path = _download_captions(url, safe_name, work_dir)
            if srt_path:
                report("Captions found — using them.")
                text = _srt_to_text(srt_path)
                used_captions = True
            else:
                if not _whisper_available():
                    return {"success": False, "error": "No captions available and Whisper isn't installed."}
                report("No captions — transcribing with Whisper large-v3...")
                audio_path = _download_audio(url, safe_name, work_dir)
                text, detected_lang = _transcribe_audio(audio_path, language=language, progress_cb=progress_cb)
            if not text.strip():
                return {"success": False, "error": "Could not extract any text from this link."}
            doc_content = f"Title: {title}\nSource: {url}\nDate saved: {datetime.now().strftime('%Y-%m-%d')}\n\n{text}"
            has_translation = False
            if detected_lang == "ur":
                translation = _translate_to_english(text, progress_cb)
                if translation:
                    doc_content += f"\n\n--- English Translation ---\n{translation}"
                    has_translation = True
            dest_path = os.path.join(COLLECTIONS_DIR, collection, f"{safe_name}.txt")
            with open(dest_path, "w", encoding="utf-8") as f:
                f.write(doc_content)
            _write_metadata(collection, safe_name, title, url, _detect_source_type(url), detected_lang, has_translation)
            report(f"Saved permanently: {title}")
            return {"success": True, "title": title, "path": dest_path, "collection": collection,
                    "used_captions": used_captions, "has_translation": has_translation}
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
    except Exception as e:
        return {"success": False, "error": str(e)}


def ingest_playlist(playlist_url: str, collection: str, language: Optional[str] = None, progress_cb=None) -> Dict:
    def report(msg):
        if progress_cb: progress_cb(msg)
    if not _yt_dlp_available():
        return {"success": False, "error": "yt-dlp is not installed."}
    report("Reading playlist...")
    video_urls = get_playlist_video_urls(playlist_url)
    if not video_urls:
        return {"success": False, "error": "Could not find any videos. Check the link is public."}
    report(f"Found {len(video_urls)} video(s). Processing one at a time...")
    results = []
    for i, video_url in enumerate(video_urls, 1):
        report(f"[{i}/{len(video_urls)}] Processing {video_url}")
        results.append(ingest_link(video_url, collection, language=language, progress_cb=progress_cb))
    succeeded = sum(1 for r in results if r.get("success"))
    return {"success": True, "batch": True, "total": len(results), "succeeded": succeeded, "results": results}


def ingest_local_media(file_path: str, collection: str, language: Optional[str] = None, progress_cb=None) -> Dict:
    def report(msg):
        if progress_cb: progress_cb(msg)
    if not os.path.exists(file_path):
        return {"success": False, "error": f"File not found: {file_path}"}
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in VIDEO_EXTENSIONS + AUDIO_EXTENSIONS:
        return {"success": False, "error": f"Unsupported file type: {ext}"}
    if not _whisper_available():
        return {"success": False, "error": "Whisper isn't installed."}
    try:
        title = os.path.splitext(os.path.basename(file_path))[0]
        safe_name = _safe_filename(title)
        report(f"Transcribing {title} with Whisper large-v3...")
        text, detected_lang = _transcribe_audio(file_path, language=language, progress_cb=progress_cb)
        if not text.strip():
            return {"success": False, "error": "No speech detected in this file."}
        os.makedirs(os.path.join(COLLECTIONS_DIR, collection), exist_ok=True)
        doc_content = f"Title: {title}\nSource: local file ({file_path})\nDate saved: {datetime.now().strftime('%Y-%m-%d')}\n\n{text}"
        has_translation = False
        if detected_lang == "ur":
            translation = _translate_to_english(text, progress_cb)
            if translation:
                doc_content += f"\n\n--- English Translation ---\n{translation}"
                has_translation = True
        dest_path = os.path.join(COLLECTIONS_DIR, collection, f"{safe_name}.txt")
        with open(dest_path, "w", encoding="utf-8") as f:
            f.write(doc_content)
        _write_metadata(collection, safe_name, title, file_path, "local_video", detected_lang, has_translation)
        report(f"Saved permanently: {title}")
        return {"success": True, "title": title, "path": dest_path, "collection": collection, "has_translation": has_translation}
    except Exception as e:
        return {"success": False, "error": str(e)}


def ingest_local_document(file_path: str, collection: str) -> Dict:
    if not os.path.exists(file_path):
        return {"success": False, "error": f"File not found: {file_path}"}
    try:
        os.makedirs(os.path.join(COLLECTIONS_DIR, collection), exist_ok=True)
        fname = os.path.basename(file_path)
        safe = ascii_filename(fname, default_prefix="doc")
        dest = os.path.join(COLLECTIONS_DIR, collection, safe)
        shutil.copy2(file_path, dest)
        safe_base = os.path.splitext(safe)[0]
        _write_metadata(collection, safe_base, fname, file_path, "local_document")
        return {"success": True, "title": fname, "path": dest, "collection": collection}
    except Exception as e:
        return {"success": False, "error": str(e)}


def scan_folder(folder_path: str) -> Dict[str, List[str]]:
    result = {"videos": [], "audio": [], "documents": []}
    if not os.path.isdir(folder_path):
        return result
    doc_exts = (".pdf", ".txt", ".md", ".docx", ".csv")
    for root, _, files in os.walk(folder_path):
        for fname in files:
            ext = os.path.splitext(fname)[1].lower()
            full = os.path.join(root, fname)
            if ext in VIDEO_EXTENSIONS: result["videos"].append(full)
            elif ext in AUDIO_EXTENSIONS: result["audio"].append(full)
            elif ext in doc_exts: result["documents"].append(full)
    return result


def _extract_drive_file_id(url: str) -> Optional[str]:
    patterns = [r"/d/([a-zA-Z0-9_-]{10,})", r"[?&]id=([a-zA-Z0-9_-]{10,})"]
    for pattern in patterns:
        m = re.search(pattern, url)
        if m:
            return m.group(1)
    return None


def ingest_google_drive(url: str, collection: str, language: Optional[str] = None, progress_cb=None) -> Dict:
    def report(msg):
        if progress_cb: progress_cb(msg)
    if not _gdown_available():
        return {"success": False, "error": "gdown is not installed. Run: pip install gdown"}
    import gdown
    os.makedirs(TEMP_DIR, exist_ok=True)
    work_dir = tempfile.mkdtemp(dir=TEMP_DIR)
    try:
        is_folder = "/folders/" in url
        if is_folder:
            report("Downloading files from Google Drive folder (public links only)...")
            try:
                gdown.download_folder(url=url, output=work_dir, quiet=True, use_cookies=False)
            except Exception as e:
                return {"success": False, "error": f"Could not access folder. Make sure it's 'Anyone with the link'. ({e})"}
            scan = scan_folder(work_dir)
            all_files = scan["documents"] + scan["videos"] + scan["audio"]
            if not all_files:
                return {"success": False, "error": "No supported files found in that folder."}
            results = []
            for doc in scan["documents"]:
                results.append(ingest_local_document(doc, collection))
            for media_file in scan["videos"] + scan["audio"]:
                results.append(ingest_local_media(media_file, collection, language=language))
            succeeded = sum(1 for r in results if r.get("success"))
            return {"success": True, "batch": True, "total": len(results), "succeeded": succeeded, "results": results}
        else:
            report("Downloading file from Google Drive (public link only)...")
            file_id = _extract_drive_file_id(url)
            if not file_id:
                return {"success": False, "error": "Could not read a file ID from that link."}
            try:
                downloaded_path = gdown.download(id=file_id, output=work_dir + os.sep, quiet=True)
            except Exception as e:
                return {"success": False, "error": f"Could not access file. Make sure it's 'Anyone with the link'. ({e})"}
            if not downloaded_path or not os.path.exists(downloaded_path):
                return {"success": False, "error": "Download failed -- file may be private or removed."}
            ext = os.path.splitext(downloaded_path)[1].lower()
            if ext in VIDEO_EXTENSIONS + AUDIO_EXTENSIONS:
                return ingest_local_media(downloaded_path, collection, language=language)
            else:
                return ingest_local_document(downloaded_path, collection)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
