# v1.15.1 Dec 13, 2026 (fix: publish stopped although the scan was clean)


## 1. **Exit code was read back empty on Windows PowerShell 5.1**

Publish.bat reported 'The scan program itself failed (exit code )' although
the scan printed '0 serious, 4 warning(s)'. In Windows PowerShell 5.1 the exit
code of a started program is empty unless the process handle is touched. Fixed
in the shared helper (tools\ps\Common.ps1, also built into install.ps1), so
Setup, the installer and winget steps are protected too. If the code is still
unreadable the output is judged instead, and Publish now trusts the scan's own
'Result: N serious' line.

## 2. **No more 'LF will be replaced by CRLF' noise**

A .gitattributes file keeps line endings stable, Publish sets core.autocrlf to
false for this project, and these harmless warnings are filtered out of the
log and the issue report.

---

# v1.15 Dec 12, 2026 (GitHub-ready: clean folders, installer, publish tools)


## 1. **Code reorganised into packages**

All Python files were grouped: core (library engine), ai (chat and Gemini),
ocr, ingest (website, Drive, files, media), ui (web app and templates) and
utils. The start file is now app\run.py (Recall.bat was updated). Every import
was rewritten and the whole program was tested again after the move. On the
first start the old flat modules of app\ are moved to _old_layout_backup, so
an upgrade over an existing install is safe; your data is not touched.

## 2. **Secret and personal-data scan**

tools\scan_secrets.py looks for API keys, tokens, password hashes, e-mail
addresses, personal paths, large files, private file types and your own list
of private words (tools\personal_terms.txt), and prints file:line for every
match. The audit of this project found no hard-coded keys. It did find a
personal e-mail in a default text, personal names used as examples in comments
and notes, and sample paths; the first two were removed (the developer name
and contact are now optional settings in .env).

## 3. **.env support and publish files**

Keys can come from a private .env file (GEMINI_API_KEYS, GROQ_API_KEY and
more; see .env.example) in addition to Settings. New: .gitignore (keys, data,
logs, models, weights, media), pyproject.toml and requirements.txt built from
the real imports, LICENSE (MIT) and a README with install, publish and known
limitations.

## 4. **One-click publish: Publish.bat**

Checks git, uses GitHub's private no-reply e-mail for commits, installs a pre-
commit scan hook, runs the scan, stops on any finding, creates the repository
(browser page or GitHub CLI), commits and pushes, and prints the install link.
Later changes: Publish.bat message. Every failure shows the step, the cause
and a hint, and writes a report you can paste into the chat.

## 5. **One-line installer for any new PC**

install.ps1 (Windows PowerShell 5.1) asks where to install, scans what is
present or missing, installs uv inside the folder, downloads Recall, creates
the environment, installs packages with a heartbeat every 20 seconds and a
warning if nothing happens for 10 minutes, and checks the result. Models and
weights are never in the repository and download on first use into models\.
Setup.bat now delegates to tools\Setup.ps1 with the same safeguards.

---

# v1.14 Nov 23, 2026 (research levels, keyword search, learning, spelling-proof search)


## 1. **Sources only in the 'doc matches' list**

The text given to the AI no longer contains book titles, collection names,
file names or pages (passages are just numbered, with the author only if you
set one). A second filter removes any title, collection or file name that
still slips into an answer, together with phrases like 'according to ...' or
'(Source: ...)'. The matching documents are shown only behind the '📚 N doc
match(es)' button next to Copy.

## 2. **The Recall icon opens a new chat**

Clicking the Recall logo now opens a fresh chat (an empty one is reused
instead of piling up). The Chat menu entry still returns to your latest chat.

## 3. **Long messages are understood**

Two real causes were fixed. First, a message starting with 'I am ...' or
'always ...' (for example 'I am writing a talk and I need ...') was saved as a
memory and answered with 'Noted' without any search; these soft triggers now
apply only to short plain statements. Second, long messages are now turned
into 2-4 short search queries (Gemini, with a rule-based fallback), the
passages are merged, and the AI is told to give the most helpful answer from
them instead of refusing when the match is partial.

## 4. **Learning is on**

Recall now has 👍 / 👎 under every answer, notices self-corrections you type
('no, I meant ...'), and can be taught words (Library -> Learning). It
remembers which documents answered which kind of question, which spellings
mean the same, and which questions it could not answer (a list of gaps in your
library). 'Learn from my corrections now' asks Gemini for better keywords for
unsatisfied questions (a few requests). This is feedback-driven learning of
the search, not retraining of a neural network. A switch turns it off.

## 5. **Keyword search in the chat**

The 🔎 button next to the chat box takes 1-10 keywords and finds every passage
that mentions them, with extreme fuzziness: every spelling that exists in your
texts, sound-alikes, Urdu / Hindi / Arabic spellings, taught words, and
optionally related words from Gemini. Match any or all keywords. Results are
grouped by keyword and document with the words highlighted, kept in the chat,
and an 'Ask Recall to explain everything found' button summarises them. In a
test on 61,000 passages, ten keywords took 2 seconds.

## 6. **Research level slider**

Under the chat box: 1 Quick, 2 Normal, 3 Deep, 4 Thorough, 5 Maximum. Levels 4
and 5 find many more passages, read them in small batches, collect exact notes
and then write a long, complete answer; Maximum takes as long as it needs. The
chat shows what it is doing ('Reading part 3 of 9 ...'). Higher levels use
more Gemini requests (about 1 at level 1, up to about 15 at level 5).

## 7. **Fuzzy search fixed (spelling variants, names with short words)**

Recall now builds a lexicon of every spelling of every word in your library,
grouped by sound, and expands each question word to all of them in Roman,
Urdu, Hindi and Arabic script (for example alam -> aalam, عالم). Phrases may
have small words between them ('Alam-e-Ghaib' style names). The failure for a two-word name came
from a bug: the exact-phrase step used ordinary words like 'tell me more
about' and found a meaningless phrase in one book that outranked everything.
Phrases now use only the content words, and passages are scored by how many of
the rare words they really contain.

## 8. **Website import: pages were overwriting each other**

Urdu page addresses were cut after 60 characters, so many different pages got
the same file name and overwrote each other (211 overwrites in your log).
Names are now readable and unique. Pages saved before are matched by their
Source address. Please run the two big website imports again; unchanged pages
are skipped, and the overwritten older texts are also kept in
data\saved_texts\_history.

## 9. **Google Drive import failed**

Your gdown version does not know the option 'remaining_ok', so the call
failed. Only the options your gdown supports are passed now, and if gdown
still fails Recall reads the folder from Google's embedded folder view and
downloads the files one by one, including sub-folders. The second method
follows Google's page layout and could not be tested against a real Drive
here, so please check the log if it reports a problem.

---

# v1.13 Nov 13, 2026 (Import: websites, Google Drive, smart paste; permanent texts)


## 1. **Import a whole website**

New **Import** page, tab Website. Paste an address and Recall reads the site:
every page and blog becomes a text document (headings kept), images go to the
image library, PDF and Word files are saved (their text is extracted), and
every video link is listed. Questions are then answered from the local copy
and cite the page address. It stays on the same site, obeys robots.txt, pauses
between requests, blocks private network addresses unless you allow them, and
re-running only updates changed pages. Pages that need JavaScript to show
their text are reported, not saved empty.

## 2. **Google Drive folders and folders on this PC**

Paste a shared Drive folder or file link and every file is saved: PDF, text,
Word, Excel, PowerPoint, images, audio, video and any other type (originals
are kept in data\imported_files and data\media). Audio and video can be
transcribed with Whisper (optional, slow on this PC). Google shows only 50
items per folder level, so a second tab imports a whole folder from this
computer, for example a Google Drive for desktop copy, with no limit. Your
source files are never changed.

## 3. **Your pasted texts can no longer be lost**

Every saved text is also written to data\saved_texts with a journal and a
history of older versions. At every start a guardian compares the ledger with
your collections and puts back anything missing or empty. A text file that
disappears from disk is archived by the library before it is dropped. Only the
Delete button inside Recall removes a text, and it moves it to data\trash.
Texts that already exist are adopted into the ledger at the next start. Texts
that were lost before this version are restored only if a copy still exists in
the caches, the trash or the old-layout backup; the Library page's restore
button now also searches the trash.

## 4. **Smart paste: one huge mixed text**

Paste everything at once and Recall cuts it into pieces and labels each: Quran
references, Hadith references, poetry, kalaam, qasida, naat, ghazal, nazm
(with the author from markers like 'Poetry by X:', 'Kalam: X' or a signature),
health tips, dua, quotes, articles. Pieces are cut out by line numbers, so
your words are never changed, and a built-in check proves that no character
was lost. Gemini is optional and only labels unclear pieces in small batches;
it never rewrites. You see a preview, can change category, author, title and
collection, and then save. The whole original paste is kept in the ledger too.

## 5. **Console no longer flooded**

The 'daily budget reached' line appeared every 5 minutes (781 times in your
log) because a finished Start request stayed switched on. It is now cleared,
the message is shown once per day, the worker sleeps until the new day, and
settings changes are logged only when something really changed. Repeating
console lines are also grouped over 15 minutes.

## 6. **Roman copies use far fewer requests**

3,569 image texts were converted one request each. Small documents are now
sent together, many in ONE request (30 documents = 1 request in the test), and
valuable collections come before images.

## 7. **Other fixes from your logs**

Questions asked while the vectors were still loading waited 21 s; they now
answer at once with the other search methods. When there is no internet,
Recall stops after one try instead of trying all keys again and again. Source
addresses are now read from the 'Source:' line of imported pages and
transcripts.

## **Note**

In Google Drive imports, check that the folder is shared as 'Anyone with the
link'. The website, Drive and smart-paste features were tested with a local
test site, a simulated Drive download and sample texts, not with your real
sites or folders.

---

# v1.12.2 Nov 6, 2026 (the Roman Urdu worker no longer drains your Gemini keys)


## 1. What happened to your keys

From 20:25 to midnight on Nov 5 the Roman copy worker started by itself and
never stopped: 277 successful requests plus about 1,700 failed attempts
(Google 'server busy'), spread over ALL keys including your chat key. Four of
the five keys reached their daily limit, and at 00:13 even 'hi' could not be
answered. Two of your keys were also set to gemini-robotics-er-2-preview, a
robotics model with a very small daily quota, which is why they ran out within
the first hour.

## 2. Gemini is now used only within limits you set

Nothing starts by itself any more. On the Library page you press Start (or
tick 'run automatically'). It stops at a daily request budget (default 60, you
can change it), it never uses your first key (that key stays free for chat),
it works only when you have not asked a question for 20 seconds, and it stops
for 30 minutes after 4 failures in a row instead of retrying all day. A Stop
button ends it at once. Every request is counted and shown as 'requests
today'.

## 3. Failed chunks were counted as finished

133 chunks failed with 'server busy' but their documents were marked as
improved. A failed chunk is now never marked done and is retried on the next
run. At start-up a one-time audit finds the chunks of earlier runs that were
never really improved and puts only those back on the to-do list; the good
ones are kept.

## 4. The same book was converted twice

After your library moved, many books existed twice (the PDF and the restored
.txt) and both were sent to Gemini. Identical texts are now converted once and
the Roman copy is reused. In answers, identical text also appears only once.

## 5. Duplicate restored texts were never tidied

The tidy-up ran while the library was still being indexed, so it found
nothing, and every result showed twice (the same book twice). The
start-up now waits for indexing to finish before the tidy-up.

## 6. A false 'not found' while indexing

'Hadith e Kirtaas' was answered 'not found' at 20:27 because the library had
indexed only 36 of its documents at that moment (the document exists). While
the library is still being read in, Recall now says so and asks you to try
again, instead of claiming the thing is missing.

## 7. Slow answers

The first question waited 25 s for the meaning-search model to load. A
question now never waits for it: it uses the other search methods until the
model is ready. Chat also moves to the next key at the first 'server busy'
instead of retrying the same key first.

## Tip

In Settings use gemini-2.5-flash-lite or gemini-2.5-flash for all keys, not
the robotics model. If Google answers 'server busy' often, switch the chat
provider to Groq for a while; it does not use the Gemini quota.

---

# v1.12.1 Nov 5, 2026 (fixes found in your logs)


## 1. Your collections were not moved (the main bug)

Your Nov 5 log says documents=0, images=0, while Nov 1 said 393 documents and
3569 images. Setup.bat had already created an empty data\collections folder,
and the tidy-up skipped moving a folder whose new place existed. Folders are
now MERGED, so the real collections, ocr_store and ocr_work move in on the
next start; any file that exists on both sides is kept safe in
_old_layout_backup\conflicts. Setup.bat no longer creates those folders.

## 2. Duplicate restored texts

Because the PDFs looked missing, 36 old texts were restored as separate
documents. After the real library is back, a tidy-up compares each restored
text with the real document of the same name and moves duplicates to
data\trash (nothing is deleted). A restored text whose content differs stays.

## 3. Roman copies: whole chunks were thrown away

Nearly every second chunk was rejected because Gemini returned one line fewer
(blank lines get dropped or merged). Lines are now sent numbered and without
blank lines, and each line is matched by its number, so one missing line only
keeps its own rule-based text. Chunks are bigger (fewer requests), the work is
spread over all your keys, waits a moment between requests, and pauses while
you are chatting.

## 4. Wrong matches for short questions

'Hadith e Kirtaas' scored 116 on unrelated books because a few consonants can
match by chance and many ordinary short lines were treated as titles. Short
queries are now trusted less, a title only counts strongly when it matches as
a whole, and a poem or verse asked for by name that scores low gives 'not
found' plus the closest list instead of a wrong answer.

## 5. Slow answers right after start

The meaning-search model was loaded twice at the same time and took 173 s (24
s on Nov 1) because indexing, recovery and Roman work ran together on your
2-core PC. It now loads first and alone, and background work (indexing,
embeddings, Roman) steps aside while a question is being answered. Interactive
chat also tries the next key sooner when Google answers 'server busy'.

## 6. Smaller things

The log now shows the real visitor address when a tunnel or Tailscale passes
it on. Restored files get their own tidy-up report in the log.

## Tip

All 5 of your keys use gemini-flash-lite-latest, so a 'server busy' (503) hits
every key at once. In Settings, give some keys a different model such as
gemini-2.5-flash-lite so Recall can switch when one model is overloaded.

---

# v1.12 Nov 5, 2026 (Batch 12 - clean folders, Library Catalog, extreme fuzzy search)

This is a FULL package (the folder layout changed). Unzip it into
D:\Tools\Recall, overwriting. The first start moves your old loose files into
the new folders by itself and keeps every old code file in _old_layout_backup.
Nothing of yours is deleted.

## 1. A clean project folder

The root now holds only Recall.bat, Setup.bat, README.md, CHANGELOG.md and
requirements.txt plus the folders app, data, logs, models, tools and venv. All
Python files are in app, the web pages in app\templates, and everything Recall
stores (collections, OCR text, Roman copies, original backups, chat database,
config) is in data. Docker, Coolify, the old media_ingest copy and __pycache__
leftovers were removed from the root. The public-link helper moved to tools.

## 2. Library Catalog (instant answers for everything scanned)

Every document, OCR'd PDF, image text, quote, hadith and WhatsApp import is
now recorded once in data\library.db with its full original text, small
searchable passages, titles and the first line of every poem. Searches take a
few milliseconds even for 12,000 passages, nothing is re-read on every
question, and a new document is searchable the moment it is saved. If the
catalog is ever deleted it rebuilds itself from the files.

## 3. Extreme fuzzy search

Questions are matched by SOUND, across scripts. Urdu, Arabic, Hindi and Roman
spellings of a word give the same sound key, so 'mast mast qalandar', 'mst mst
qlndr', the Urdu spelling and the Hindi spelling all find the same lines, and
spelling mistakes still reach the right book. It works together with exact phrase search, full-text search,
title search and search by meaning. PDF text with Arabic presentation forms
(the old Naat Nadeem extraction) is cleaned first, which is why such text
could not be found before.

## 4. Wrong poetries fixed

The real cause: words such as 'search', 'generate' and 'result' inside a
question were treated as a request for the WEB, so the library was skipped.
The web is now used only when you clearly ask for it. A poem asked for by name
that is not clearly found is no longer answered with a similar-sounding one;
Recall says so and lists the closest titles.

## 5. Closest titles list

When nothing matches, the reply lists the closest titles, headings and first
lines (with book, author and page), numbered.

## 6. Older text brought back, and nothing is lost any more

The Library page has 'Bring back older text'. It reads every older extraction,
previous OCR text and replaced version and restores what is missing; text that
differs from the current version is added next to it as '(old text)'. It also
runs once by itself at the first start. The causes of the losses were fixed:
saving a text with the same name now keeps the old text in data\versions,
deleted documents and collections move to data\trash, 're-read all PDFs' moves
the old cache aside, and a half-finished re-OCR can no longer overwrite a
fuller older text.

## 7. Roman Urdu copies, originals untouched

Every Urdu, Arabic and Hindi document gets a separate Roman copy in
data\roman_store (same number of lines as the original). It is made instantly
by rules and then improved in the background with Gemini in small pieces,
resuming after limits or restarts. The exact original extracted text is kept
in data\urdu_backup and is what Recall returns when you ask for the original.
New Urdu content is picked up automatically.

## 8. Author per book

Library page: type an author once for a book (or tick several rows) and every
answer from that book credits him. Authors are stored in
data\doc_authors.json, so they survive any rebuild.

## 9. Cross-language answers

An English question can now find Arabic, Urdu or Hindi text: the question is
also expressed as keywords in those scripts (Gemini, cached) and the
multilingual meaning search is used. The answer gives the original text, the
reference and a translation in your language.

## 10. Chat fixes

No more 'I am Recall...' in every answer (only when asked). File paths are
never shown. Every message has a date and time. 'N doc match(es)' can be
tapped to list the matching books with collection, author and page. On the
phone the answer is produced in the background and the question is saved at
once, so locking the screen or a reload can no longer lose the chat; the page
no longer reloads after an answer, no longer opens a new chat when reopened,
and the keyboard no longer pops up by itself.

## 11. Gemini OCR page

Images that already have their text count as read, so the 'none scanned'
message is gone and thousands of images are not scanned again. The page also
stopped hashing every image and opening every PDF on each visit (it took 223
seconds in your log).

## 12. Speed and log findings

Chat took 20 seconds or more because semantic search compared every vector in
plain Python and a heavy reranker ran on every question; both were replaced
(matrix search, no reranker). Each question now logs its stage timings. The
waitress socket errors on Windows are reduced with better server limits, the
login has a lockout after 6 wrong tries, the real visitor address is logged
behind Tailscale or a tunnel, and the tab-icon 404 is fixed.

## Important

Your config.json in the last zip contained your Gemini keys and password hash
in plain text. Revoke and recreate those keys, and never share that file.

---

# v1.11 Oct 19, 2026 (Batch 11)

Only the changed and new files are in this package. Copy each one over the
file with the same name inside `D:\Tools\Recall\` (the `templates` folder
goes into `D:\Tools\Recall\templates\`), then restart Recall. No new pip
packages. Your existing Gemini key keeps working: it appears in the new
key list by itself.

## What changed

### 1. Several Gemini keys, one model each (Settings -> Gemini API keys)

Add up to 8 keys made with different Google accounts. For every key press
"Load models" and pick its own model, then Save. "Test this key" checks it.

When Google says a key's limit is reached, Recall puts that key to rest and
sends the very same request with the next key, at once, with no error and no
waiting. A per-minute limit ends in about a minute; a daily limit ends at
midnight Pacific time. The rest times are remembered after a restart, so a
used-up key is not knocked on again and again. A key Google rejects as
invalid is skipped. A short rest (under about 100 seconds) is simply waited
out when every key is resting.

Chat, OCR, translation and punctuation all use these keys. Each key can be
switched on or off for OCR and for chat. You can use the keys one after
another (default) or spread evenly (faster). The same key can be listed
twice with two models, because Google counts the free limit per model. Keys
are never shown in full on the page.

### 2. When every key is at its limit: pause, not failure

Your log showed the old behaviour: each page waited about 3 minutes and then
failed (about 300 warnings a day). Now the job pauses cleanly at once,
everything read so far is kept and searchable, and a banner says when the
first key is back. Add another key, or wait, then press Continue.

### 3. Continue (new button) and "Unfinished jobs"

Stop, a limit, closing Recall or a crash no longer loses your place. The top
of the Gemini OCR page lists unfinished jobs with a Continue and a Discard
button, and the progress panel also gets a Continue button. Continue starts
at the first unfinished file and, inside a PDF, at the first unread page.
Failed files are tried again. The uploaded files are kept until the job is
finished or discarded.

### 4. A stopped PDF never starts from page 1 again

Progress is saved after every page. Starting the same PDF again, as a new
upload or from "Reprocess", now continues from the last finished page. The
old Reprocess always restarted from the beginning; that is fixed. A new
"Start over" box in the Reprocess tab exists for when you really want that.
The pages read before you stopped are searchable straight away.

### 5. PDFs with real text skip Gemini (smart mode, on by default)

A PDF page that already has real, copyable text is read directly: no page
pictures, no Gemini, no quota. Only scans, handwriting, garbled old-font
text and pages that are one big picture go to Gemini. A mixed PDF uses
Gemini only for its scanned pages. Check boxes and tables show which files
have "real text, no Gemini needed". Turn the smart option off in the reading
options if you ever want Gemini on everything.

### 6. Reprocess: auto-select

Ticking "Only items not yet read by Gemini" now ticks them for you (PDFs and
images, with a "PDFs only / Images only" choice). PDFs that already have real
text are left out. Partly read ones are included (can be switched off).

### 7. Left menu scrolls

The left menu now scrolls when the window is short, and the log-out button
stays at the bottom.

### 8. Quieter CMD window

The black window now shows events, not noise: the full system table moved to
the log file, normal page lines appear once per 10 pages, and a line that
keeps repeating is shown twice and then counted ("repeated 40 more times").
The log FILE still records everything, except the "progress polling" requests
(3,300 lines a day in your log), which are counted instead. To see everything
in the window again, start Recall with the setting RECALL_CONSOLE_LEVEL=DEBUG.

### 9. Fixes from your logs

- Google refused about 50 pages as "recitation" and cut off 2 as too long.
  Such a page is now read again in 2 or 3 horizontal bands, which avoids both.
  Large answers can be up to 16,000 tokens (was 8,000).
- About 38 percent of punctuation results were thrown away. Gemini's answer
  is now used only as a source of punctuation marks, placed on your ORIGINAL
  words. A word can never change, and far more results are accepted. The log
  now says why a piece was not applied.
- Stopping or finishing no longer waits 1 to 2 minutes for the search index:
  it updates in the background.
- The old Gemini OCR box in Settings (which put the key into the page) is
  replaced by the key list above.
- Tesseract is not installed on this PC, so the local fallback never ran.
  It is optional now that several keys exist.

## Files in this package

```
app.py                      -> OVERWRITE
chat_engine.py              -> OVERWRITE
gemini_ocr.py               -> OVERWRITE
ocr_jobs.py                 -> OVERWRITE
UPGRADE_NOTES.md            -> OVERWRITE
gemini_pool.py              -> NEW (next to app.py)
templates\base.html         -> OVERWRITE
templates\settings.html     -> OVERWRITE
templates\ocr.html          -> OVERWRITE
```

New files created by Recall itself: `gemini_pool_state.json` and the folder
`_ocr_work\jobs`.

## Known limits

- Free Gemini limits are per Google project and per model. Keys from the
  same Google account usually share the limit; use different accounts.
- Double-check roughly triples the requests per scanned page. With few keys,
  turn it off for very large scanned books.
- The reset time of a daily limit is worked out from Pacific time. If a
  key is still refused when Recall expects it to work, press "Try all keys
  again now" in Settings.
- Files with a fully Urdu name are still saved as `file_xxxxxxxx.pdf`.

## Ideas to make it better next

- A small "keys used today" counter per key, to plan the day's quota.
- Queue several OCR jobs and let them run overnight, resting on limits.
- Side-by-side viewer (page picture next to its text) to correct a word by
  hand and keep the correction.
- Optional local Tesseract with Urdu data as an offline last resort.
- A word list of often misread names that is applied after every OCR run.

## Please send the log

Send `D:\Tools\Recall\logs\recall.log` (and the dated files) after you
try several keys and the Continue button.

---

# v1.10 Oct 16, 2026 (Batch 10)

Only the changed and new files are in this package. Copy each one over the
file with the same name inside `D:\Tools\Recall\` (the `templates` folder
goes into `D:\Tools\Recall\templates\`), then restart Recall.

One optional extra: run this once so the QR code and the RAM line in the log
work (both are skipped safely if you do not):

    uv pip install --python "D:/Tools/Recall/venv/Scripts/python.exe" qrcode psutil

(forward slashes and quotes, so it also works in Git Bash)

## What changed

### 1. Gemini OCR (new page "Gemini OCR" in the left menu)

Reads PDFs, images (JPG, PNG, WEBP...), Word (.docx) and text files with
Gemini, including cursive handwriting. The default mode is written for
Urdu Nastaliq handwriting; "Printed" and "Mixed" modes are available.

Nothing large is sent to Gemini in one piece. A PDF goes one page per
request (each page is shrunk and compressed first), a very tall image is cut
into strips at blank rows, and long text for the punctuation pass goes in
pieces of about 2500 characters. Pages are joined back in order.

Every request is retried when Google is busy (429, 500, 503, timeouts) and
an empty answer is retried two more ways. If the PC restarts or you press
Stop, running the same file again continues from the last finished page.

Accuracy options (all on by default for handwriting):

- Double-check: each page is read twice; if the readings differ, Gemini
  looks at the image a third time and settles it.
- Punctuation: a separate pass adds commas, full stops, question marks,
  exclamation marks and quotes. It is checked word by word and thrown away
  for any piece where a word would change, so it cannot alter the text.

PDFs go into a collection; the original file is never modified. The Gemini
text is stored in `ocr_store\` and used by search automatically (including
the "which page" search). Images go to the Images gallery.

### 2. Reprocess old files with Gemini

The second tab of the same page lists the PDFs in your collections and the
images in the gallery. Tick one, many or all (filters: collection, name,
"only PDFs not yet read by Gemini") and press Reprocess. The old text is
kept as a `.prev` backup. The Collections page has a new button that opens
this tab; the old "Reprocess All PDFs" button is renamed "Re-read all PDFs
(no AI)" because that is all it ever did.

### 3. Main screen cleaned up

The "+ New Chat" button and the Gemini model name/picker were removed from
the top bar of the chat screen. The "+ New Chat" button in the left chat
list is still there, because it is the only way to start a new chat. The
model can still be changed in Settings.

### 4. "Already OCR'd?" check with "Remember my choice"

Files are recognised by their content (SHA-256), so a renamed copy is still
found. It is checked on the Gemini OCR page, on the bulk image upload and
when a PDF is OCR'd from chat. You can skip or re-OCR each file, apply one
choice to all, and tick "Remember my choice". The saved choice can be
changed any time in Settings ("OCR: files already read by Gemini").

In chat, an already-read PDF is not read again; say "re-OCR this and save
it in <collection>" to force it.

### 5. Requirements check (the new requirements list)

- Setup now uses uv (`uv venv`, `uv pip install`). It was using pip.
- Startup asks: this computer only, or network mode for a phone or tablet
  on the same Wi-Fi (shows a QR code). "Remember my choice" is supported;
  press C within 5 seconds at start to choose again.
- The address shown for the phone is now the real Wi-Fi address. Before, it
  showed the Tailscale address (100.x.x.x), which only works if the phone
  also runs Tailscale. Both are shown now, clearly labelled.
- The window never closes by itself: Recall.bat always waits for a key and
  shows where the log is when something fails.
- Logs now record everything: every web request with time taken, every
  Gemini retry, every OCR page, system details at start (Windows, CPU,
  RAM, free disk space, library versions; never keys), a full traceback for
  any crash (also inside background threads), and why Recall stopped.
- Model caches and temp files are kept on D: (set in Recall.bat).
- Urdu/Arabic letters in code are now `\u` escapes (no right-to-left text
  in the source). File and folder names are English-only everywhere: the
  old rule still let Urdu letters through. A name that has no English
  letters becomes `file_1a2b3c4d.pdf`; the original name stays in the log.
- Enter now moves to the next field in forms; on the last field it submits.
- Gemini calls (chat, translation, OCR) now retry on busy servers.

### 6. Fixes from your logs

- The file name of an attached PDF was being searched as part of your
  question and polluted the results. It is now removed before searching.
- Chat errors (for example a failed Gemini call) were logged as normal
  answers. They are now logged as warnings, and each chat line lists the
  top documents it found, so a weak answer can be traced.
- Attached files are now logged (name, characters read, scanned or clean).
- A blank login submit is now logged as a blank submit, not a failed login.
- A page with only a few thin lines of handwriting is never treated as
  blank (blank detection looks at real pixels and is deliberately strict).

## Files in this package

```
app.py                     -> OVERWRITE
chat_engine.py             -> OVERWRITE
search.py                  -> OVERWRITE
smart_ocr.py               -> OVERWRITE
images.py                  -> OVERWRITE
precise_extract.py         -> OVERWRITE
media_ingest.py            -> OVERWRITE
whatsapp_import.py         -> OVERWRITE
Recall.bat                 -> OVERWRITE
setup.bat                  -> OVERWRITE (only used on a fresh install)
requirements.txt           -> OVERWRITE
UPGRADE_NOTES.md           -> OVERWRITE
gemini_ocr.py              -> NEW (next to app.py)
ocr_jobs.py                -> NEW
ocr_registry.py            -> NEW
ocr_sidecar.py             -> NEW
sysinfo.py                 -> NEW
util_names.py              -> NEW
templates\ocr.html         -> NEW
templates\base.html        -> OVERWRITE
templates\chat.html        -> OVERWRITE
templates\collections.html -> OVERWRITE
templates\images.html      -> OVERWRITE
templates\settings.html    -> OVERWRITE
```

New folders `ocr_store`, `_ocr_work` and the files `ocr_registry.json` and
`launch_choice.json` are created by Recall itself when needed.

## Known limits

- A file whose name is fully in Urdu is stored as `file_xxxxxxxx.pdf` (your
  English-only file name rule). Rename it in Roman Urdu before uploading if
  you want a readable title in search results.
- Double-check roughly triples the Gemini requests per page. On a free key
  with a daily limit, turn it off for very large printed books.
- Duplicate detection only knows files read from this version onward;
  PDFs OCR'd earlier are not in the memory yet.
- Only one OCR job runs at a time, to protect your quota and RAM.

## Ideas to make it better next

- Side-by-side viewer: the page image next to the OCR text, to correct a
  word by hand and have the correction kept.
- Keep a list of words Gemini often misreads (names, poets) and apply it as
  a fix-up after every OCR run.
- Queue several OCR jobs instead of one at a time.
- Show an estimate of requests and time before a big job starts.
- An "OCR overnight" option that pauses and resumes around the daily limit.

## Please send the log

After trying the Gemini OCR page, send `D:\Tools\Recall\logs\recall.log`
(and the dated files next to it). It now records every OCR step, so a bad
page can be traced exactly.

---

# v1.9 Oct 2, 2026 (Batch 9)

Only the changed files are in this package. Copy each one over the file with
the same name inside `D:\Tools\Recall\` (the `templates` folder goes into
`D:\Tools\Recall\templates\`), then restart Recall. No new pip packages.

## What changed

1. **WhatsApp chat import (new page: "WhatsApp Import" in the left menu).**
   Every dated message becomes its own separate entry (own file, own search
   record) with a header: chat name, date, time, sender, and an automatic
   category guess (Quran reference / Hadith / Poetry-Kalaam / Regulations /
   Important points / Link / General). Nothing is merged, so a poem can no
   longer pull in the hadith next to it. Steps: choose the exported `.zip`,
   `.txt` or `.html` -> "Read & preview" (nothing is saved yet) -> pick a
   collection -> "Import". WhatsApp notices ("You were added"), media-only
   lines and picture-only messages are left out. Re-importing the same chat
   overwrites the same entries (no duplicates). Optional: read the text inside
   attached images (needs the Gemini key) and add attached PDFs.
2. **Clean copy.** The Copy button (and Ctrl+C / right-click Copy on selected
   text inside an answer) now gives plain text: paragraphs, bullets and
   numbering are kept; `*`, `**`, `__`, `#`, `>`, `>>>`, `<<<` and `---` are
   removed. The answer on screen still looks decorated.
3. **Numbering fix.** A numbered list interrupted by quote blocks restarted at
   1 each time (Quote 1, Quote 1, ...). The real number is now kept (1, 2, 3 ...),
   on screen and in saved chats. The AI is also told never to repeat a number.
4. **About Recall.** New file `about_recall.txt` (edit it any time, no restart
   needed). Questions like "who made you / who developed Recall / tell me about
   yourself" are answered directly from that file, with no AI involved, so the
   developer name cannot be replaced by a guess.
5. **Settings:** the whole "Remote Access -- LocalTunnel" section was removed.
   (`start_tunnel.bat` itself was not touched.)

## Files in this package

```
app.py                    -> OVERWRITE
chat_engine.py            -> OVERWRITE
whatsapp_import.py        -> NEW (put next to app.py)
about_recall.txt          -> NEW (put next to app.py)
UPGRADE_NOTES.md          -> OVERWRITE
templates/whatsapp.html   -> NEW
templates/base.html       -> OVERWRITE
templates/chat.html       -> OVERWRITE
templates/settings.html   -> OVERWRITE
```

## Known limits

- The category on each WhatsApp entry is a keyword-based guess, not a verified
  label. "Auto-sort" files entries by that guess, so use one collection of your
  own if you want zero risk of misfiling.
- After an import, Recall makes the new entries searchable in the background;
  on a slow PC with the semantic model this can take several minutes and chat
  may feel slow until it finishes. The page shows when it is done.

## Please send the log

After trying the WhatsApp import, copy `D:\Tools\Recall\logs\recall.log`
(it now records every entry written, skipped and failed) so it can be rechecked.

---

# v1.8 (Batch 8) -- Recall Upgrade Package

Only the changed files -- overwrite at the matching paths in
`D:\Tools\Recall\`, then restart Recall. No new pip packages needed.

## Answering your two direct questions first

**"Where are the logs, so I can send them here?"**
`D:\Tools\Recall\logs\recall.log` -- created automatically the moment
you restart Recall with this update. One file per day (it rotates at
midnight and keeps 60 days), containing logins, logouts, every chat
question and how it got answered, errors, and bulk OCR activity, for
every account. Just open that file (or the previous day's, named like
`recall.log.2026-09-16`) and paste the relevant part here.

**"What does 'Task queue depth is N' mean?"**
Waitress (the production server Recall now runs on) keeps a queue of
incoming requests waiting for a free worker thread. A depth of 1-2 is
completely normal and harmless. What your log showed climbing to 9-12
right around two "Loading weights" lines is your semantic search
model being loaded on your CPU -- on this hardware (2-core i3, 12GB
RAM), that briefly uses enough CPU that other requests (page loads,
status polling, etc.) have to wait their turn. It's not an error and
nothing crashed; it's your machine being genuinely busy for a few
seconds. See item 6 below for what actually helps.

## What's new/fixed

### 5 & 9. Real logging, restored -- and now it persists
Switching to waitress (last batch's fix for the multi-hour slowdown)
had a side effect I didn't catch at the time: waitress doesn't print
per-request activity the way Flask's old dev server did, so you lost
visibility into logins/chats/errors as they happened. Fixed properly,
and better than before: a real `logging` setup that writes every
login, logout, chat question + outcome (direct match / found N
results / **NOT FOUND** / general reply), and any error, to both the
console AND `logs\recall.log` -- tested end-to-end (failed login,
successful login, a chat that fails to find anything, logout -- all
confirmed showing up correctly in the file).

### 7. Short single-keyword searches now work
Found the actual cause: a query with only one real word (like "sabr"
or "patience" alone) was being silently treated as "too trivial to
search" before it ever reached the search logic -- a leftover rule
that assumed anything short must be small talk ("hi", "ok"). Fixed to
only skip actual greetings/filler, tested against both cases (short
real search terms now work; "hi"/"thanks"/"ok" still correctly don't
trigger a pointless search).

### 1, 2, 3, & 4. Bulk-uploaded quotes are now stored properly, and findable in any language
This was a genuine two-stage gap: OCR was extracting text, but storing
it as one raw dump with no structure. Bulk image OCR now runs a second
pass after extraction that restructures every quote into:
```
Original Language: Urdu
Quote (Original): <the quote, original script>
Quote (Roman transliteration): <if not already Latin script>
Quote (English translation): <if not already English>
Author: <if actually present in the image, otherwise "Not specified">
```
This solves all four things you asked for together:
- The full quote AND its author are captured and stored as one unit
  (the OCR prompt was also strengthened to explicitly hunt for small
  attribution text in corners/edges, not just the main quote).
- Storing the English translation alongside the Urdu/Hindi original is
  what actually makes an English question find an Urdu/Hindi quote --
  tested this exact scenario end-to-end (an Urdu quote with an author,
  bulk-uploaded, then found via an English question, with the author
  correctly included in what gets retrieved).
- Recall's instructions now explicitly say: when answering from one of
  these, always include the author, and if the question's language
  differs from the quote's original, say so and show the original text
  too -- not just a translation.
- If the "polish" step ever fails (no Gemini key, API hiccup), the raw
  extracted text is kept as a safe fallback rather than losing anything.

### 6. Slow first load after a long break (Tailscale)
Two contributing factors, one now improved: the semantic search model
now loads in the background the moment Recall starts, instead of
waiting for whoever's first request happens to trigger it -- so a
*fresh restart* won't have a slow first search. What this can't fully
fix: after your PC has had Recall sitting idle for a long stretch,
Windows can page an idle process's memory out under your machine's
12GB limit, and Tailscale itself may need a moment to re-establish the
tunnel -- both show up as exactly the "doesn't load, retry works"
pattern you described, and are OS/network-level, not something app
code can eliminate outright.

### 8. Two real performance fixes (search re-scanning)
Found genuine unnecessary work: every single search or chat request
was re-scanning every file in every collection from disk, AND
re-reading and re-parsing every cached embedding file, from scratch,
every time -- costs that scale with your library size (now hundreds of
files bigger thanks to bulk OCR). Both are now cached in memory and
only actually refreshed every few seconds instead of on every request
-- tested that real changes (a new document, a new embedding) still
show up correctly, just with a small (few-second) delay instead of
zero delay, in exchange for meaningfully less repeated disk/CPU work
under everyday use.

## Files in this package

```
media_ingest/app.py             -> OVERWRITE (logging system, bulk OCR routes updated)
media_ingest/chat_engine.py     -> OVERWRITE (short-keyword fix, quote-answering instructions)
media_ingest/search.py          -> OVERWRITE (scan throttle, shared logger)
media_ingest/semantic_search.py -> OVERWRITE (embedding cache)
media_ingest/smart_ocr.py       -> OVERWRITE (polish stage, stronger OCR prompt)
```

Nothing here touches your data, config, or existing images/documents.

## Trying the fixes

- Search for something using just one short keyword.
- Bulk-upload an Urdu or Hindi quote image, then ask about it in
  English -- it should find it, mention the original language, and
  include the author.
- After restarting, check `logs\recall.log` -- you should see a
  startup line, and everything from then on.
