"""
images.py -- tagged image collection for "send me images of <person>"
requests in chat.

Deliberately tag-based, not automatic face recognition: you upload a
photo and tell Recall who's in it (one photo can have multiple
people). This is simpler and more reliable than automatic face
detection (which needs a heavy, sometimes fragile dlib/face_recognition
install), and just as effective since you're doing the tagging
yourself at upload time anyway.
"""

import os, json, re, zipfile, tempfile
from datetime import datetime
from typing import List, Dict

from utils import paths
IMAGES_DIR = os.path.join(paths.COLLECTIONS_DIR, "images")
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")
from utils.util_names import ascii_filename

ZIP_TEMP_DIR = os.path.join(paths.TEMP_DIR, "image_zips")


def _meta_path(filename: str) -> str:
    base = os.path.splitext(filename)[0]
    return os.path.join(IMAGES_DIR, f"{base}.meta.json")


def save_image(file_storage, filename: str, people: List[str], note: str = "") -> Dict:
    """Saves an uploaded image (a Flask FileStorage) with person tags."""
    os.makedirs(IMAGES_DIR, exist_ok=True)
    safe = ascii_filename(filename, default_prefix="image")
    dest = os.path.join(IMAGES_DIR, safe)
    try:
        file_storage.save(dest)
    except Exception as e:
        return {"success": False, "error": str(e)}

    meta = {
        "filename": safe,
        "people": [p.strip() for p in people if p.strip()],
        "note": note.strip(),
        "uploaded_at": datetime.now().isoformat(),
    }
    try:
        with open(_meta_path(safe), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

    return {"success": True, "filename": safe, "people": meta["people"]}


def _ocr_text_path(filename: str) -> str:
    """
    A companion .txt file, same base name as the image, saved directly
    in IMAGES_DIR -- which is itself a normal collection folder under
    COLLECTIONS_DIR. search.py's indexing already scans every
    collection for .txt files, so writing the OCR'd text here makes it
    searchable/found by chat automatically, with zero changes needed
    to search.py. The image filename inside the text lets a search
    result or AI answer say exactly which photo it came from.
    """
    base = os.path.splitext(filename)[0]
    return os.path.join(IMAGES_DIR, f"{base}.txt")


def save_ocr_text(filename: str, text: str) -> None:
    if not text.strip():
        return
    os.makedirs(IMAGES_DIR, exist_ok=True)
    content = f"[Extracted from image: {filename}]\n\n{text.strip()}\n"
    with open(_ocr_text_path(filename), "w", encoding="utf-8") as f:
        f.write(content)


def has_ocr_text(filename: str) -> bool:
    return os.path.exists(_ocr_text_path(filename))


def save_image_from_path(source_path: str, dest_filename: str, people: List[str] = None,
                          note: str = "", ocr_text: str = "") -> Dict:
    """
    Like save_image(), but for a file already sitting on disk (used by
    the bulk upload pipeline, where files are saved to a temp folder
    first so OCR can run in a background thread without holding the
    original HTTP request open) rather than a live Flask upload.
    """
    os.makedirs(IMAGES_DIR, exist_ok=True)
    safe = ascii_filename(dest_filename, default_prefix="image")
    dest = os.path.join(IMAGES_DIR, safe)
    try:
        import shutil
        shutil.copy2(source_path, dest)
    except Exception as e:
        return {"success": False, "error": str(e)}

    meta = {
        "filename": safe,
        "people": [p.strip() for p in (people or []) if p.strip()],
        "note": note.strip(),
        "uploaded_at": datetime.now().isoformat(),
        "ocr_method": None,
    }
    if ocr_text.strip():
        save_ocr_text(safe, ocr_text)
        meta["has_ocr_text"] = True
    try:
        with open(_meta_path(safe), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

    return {"success": True, "filename": safe}


def list_images() -> List[Dict]:
    if not os.path.isdir(IMAGES_DIR):
        return []
    results = []
    for fname in sorted(os.listdir(IMAGES_DIR)):
        if not fname.lower().endswith(IMAGE_EXTENSIONS):
            continue
        meta_path = _meta_path(fname)
        meta = {}
        if os.path.exists(meta_path):
            try:
                with open(meta_path, encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                pass
        results.append({
            "filename": fname,
            "people": meta.get("people", []),
            "note": meta.get("note", ""),
            "has_ocr_text": has_ocr_text(fname),
        })
    return results


def find_images_for_person(name: str) -> List[Dict]:
    """Case-insensitive, partial-match search across tagged people."""
    name_lower = name.lower().strip()
    if not name_lower:
        return []
    matches = []
    for img in list_images():
        for p in img["people"]:
            if name_lower in p.lower() or p.lower() in name_lower:
                matches.append(img)
                break
    return matches


def list_all_people() -> List[str]:
    people = set()
    for img in list_images():
        for p in img["people"]:
            people.add(p)
    return sorted(people)


def delete_image(filename: str) -> bool:
    fpath = os.path.join(IMAGES_DIR, filename)
    meta_path = _meta_path(filename)
    ocr_path = _ocr_text_path(filename)
    ok = False
    if os.path.exists(fpath):
        os.remove(fpath)
        ok = True
    if os.path.exists(meta_path):
        os.remove(meta_path)
    if os.path.exists(ocr_path):
        os.remove(ocr_path)
    return ok


def create_zip_of_images(filenames: List[str], zip_label: str = "images") -> str:
    """Creates a zip in a temp folder and returns its full path."""
    os.makedirs(ZIP_TEMP_DIR, exist_ok=True)
    safe_label = re.sub(r"[^A-Za-z0-9\-]", "_", zip_label)[:30]
    zip_path = os.path.join(
        ZIP_TEMP_DIR, f"{safe_label}_{datetime.now().strftime('%Y%m%d%H%M%S')}.zip"
    )
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for fname in filenames:
            fpath = os.path.join(IMAGES_DIR, fname)
            if os.path.exists(fpath):
                zf.write(fpath, fname)
    return zip_path
