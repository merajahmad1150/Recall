# **Recall** — personal knowledge base + AI chat

**Recall** keeps your own books, poetry, hadith / Quran references, notes, websites, Google Drive folders and
audio/video in one private library on your PC, and answers questions from it in Urdu, Roman Urdu, Hindi, Arabic
and English. It reads scanned books (Gemini OCR), makes Roman-Urdu copies for better search, finds words even when
they are spelled differently (*Alam / Aalam / عالم*), and never changes your original texts.

> **Private by design.** Your library, chats, keys and models live only in the Recall folder on your PC.
> Nothing of that is ever uploaded to GitHub (see *What is never published*).

## **Install on a new PC (one line)**

Open **Windows PowerShell 5.1** (normal, not admin) and paste:

```powershell
irm https://raw.githubusercontent.com/merajahmad1150/Recall/main/install.ps1 | iex
```

The installer asks **where to install** (for example `D:\Tools\Recall`), shows a table of what is **present / missing /
optional**, downloads Recall, creates the Python environment inside that folder and checks everything. If anything goes
wrong it stops, says which step failed, and **copies an issue report to your clipboard** to paste into the chat.
Running the same line again **updates** Recall and keeps your data.

## **Install from a clone (manual)**

1. `git clone https://github.com/merajahmad1150/Recall.git D:\Tools\Recall`
2. Double-click **`Setup.bat`** (uses `uv`; every step prints `[HH:mm:ss]`; the window stays open on errors).
3. *(Optional)* copy **`.env.example`** to **`.env`** and fill in keys. Keys can also be pasted in Recall → Settings.
4. Double-click **`Recall.bat`**. It asks whether to open on this PC only or on your Wi-Fi (phone/tablet).

## **Hardware assumptions (low-spec, CPU only)**

Designed and tested for an **Intel Core i3-5010U, 12 GB RAM, HDD + SSD, no GPU**. Expect:

* first start after an upgrade: the library is (re)indexed in the background (minutes for thousands of documents);
* the meaning-search model loads in ~25 s – 3 min; searching itself takes milliseconds;
* **Whisper large-v3 on this CPU is very slow** (audio runs much longer than real time) — use it only when you must;
* Gemini (cloud) does OCR, Roman Urdu and cross-language help: add a key to switch those features on.

## **What it can do**

* **Chat** with your library; **research level** slider (Quick … Maximum); **🔎 keyword search** (1–10 keywords, every spelling);
  👍/👎 and corrections make it learn; answers never print file names or paths (sources sit behind “doc matches”).
* **Import**: whole websites, Google Drive folders / files, folders on this PC, and **Smart paste** (one huge mixed text
  is cut into labelled pieces — words are never altered, a check proves it).
* **Library**: every text is stored once in a catalog with full-text + sound-based fuzzy search; Roman Urdu copies; original
  backups; authors per book; **saved texts are permanent** (ledger) and restored automatically if a file goes missing.
* **OCR** of scanned PDFs / images with Gemini (small chunks, key rotation, daily budget), WhatsApp import, credentials vault.

## **Folder structure**

```
Recall\
  Recall.bat            start Recall
  Setup.bat             first-time install (uv venv + packages)
  Publish.bat           publish / update on GitHub (scans for secrets first)
  install.ps1           the one-line installer (irm ... | iex)
  README.md  CHANGELOG.md  LICENSE
  requirements.txt  pyproject.toml  .env.example  .gitignore
  app\
    run.py              entry point used by Recall.bat
    core\               library engine: catalog, search, fuzzy lexicon, learning, research, keyword search,
                        smart paste, ledger, roman store, recovery, memory, vault
    ai\                 chat_engine (chat + prompts), gemini_pool (keys, models, limits)
    ocr\                Gemini OCR, OCR jobs, sidecar text, registry
    ingest\             website, Google Drive, files, media, WhatsApp, images, import jobs
    ui\                 server.py (Flask app), routes, accounts, chats, templates\ (web pages)
    utils\              paths, .env reader, busy / progress helpers, system info
  tools\                Setup.ps1, Publish.ps1, scan_secrets.py, check_install.py, ps\ (shared PowerShell parts)
  data\                 YOUR library, chats, keys, OCR text, caches      (never published)
  logs\  models\        log files, downloaded AI models                  (never published)
  .venv\                Python environment created by Setup.bat          (never published)
```

## **Models, weights and keys — what is NOT in the repository**

* **No model weights are committed.** The multilingual meaning-search model (~470 MB) and Whisper large-v3 (~3 GB, only if
  you transcribe) **download automatically on first use into `models\`**. `Setup.bat` offers to fetch the first one now.
* **No keys or passwords.** Gemini / Groq keys go in **`.env`** (see `.env.example`) or in Settings (`data\config.json`).
  Both are in `.gitignore`.
* Optional programs (not Python): **FFmpeg** (audio/video), **Tesseract** and **Poppler** (fallback OCR), **Git** (publishing).
  The installer shows which are missing and the `winget` command for each.

## **Publish to GitHub (step by step)**

1. Make sure **`Recall.bat`** works on your PC.
2. Double-click **`Publish.bat`**. It checks git, makes the repository, runs the **secret / personal-data scan**
   (it stops on any key, password, personal term, big file or private file type), shows what will be uploaded, commits and pushes.
3. First time only: a browser page opens with the repository name filled in. Leave *README / .gitignore / license* unticked,
   click **Create repository**, return to the window and press Enter.
4. It prints the repository link and the **install command** for other PCs.
5. **Later changes:** double-click `Publish.bat` again (or run `Publish.bat "what I changed"`). Add private words that must
   never be published to `tools\personal_terms.txt` (copy `personal_terms.example.txt`).

The repository must be **public** for the `irm ... | iex` line to work without a login.

## **What is never published**

`data\`, `logs\`, `models\`, `.env`, `*.key`, `*.pem`, `credentials.json`, databases, audio / video / images / PDFs / Office files,
model weights (`*.pt *.safetensors *.onnx *.bin ...`), `tools\personal_terms.txt`, `_old_layout_backup\`, and anything the scan flags.
A git **pre-commit hook** repeats the scan on every commit, and commits use GitHub's private no-reply e-mail address.

## **Known limitations**

* Windows only (`.bat` / PowerShell 5.1). Tested on Windows 11.
* Web import cannot read pages that show their text only through JavaScript; Google shows at most 50 items per Drive folder
  level (use *Folder on this PC* with a Google Drive for desktop copy for more).
* Poems inside books are found by their lines and headings, not split into one record per poem.
* Roman-Urdu copies without Gemini are rule-based (good for search, sometimes awkward to read).
* The learning feature is feedback-driven search tuning, not neural-network training.
* Publicly exposing Recall (tunnels) invites scanners; prefer Tailscale or the local Wi-Fi. Login locks after 6 wrong tries.

## **Ideas for further improvement**

Per-poem records, a Quran-verse / hadith-number index, automatic backups of `data\` to another drive, voice search, a
share-to-Recall phone shortcut, and a small test suite in `tests\`.
