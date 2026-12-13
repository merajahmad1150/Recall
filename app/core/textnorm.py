"""
textnorm.py -- script handling for Urdu / Arabic / Hindi / English text.

* normalize()      -> cleans a text so the SAME word always looks the same: Arabic "presentation
                      forms" (what many PDFs give: ﺳﺮ ﺑﺎزار) become normal letters, diacritics and
                      tatweel are dropped, look-alike letters (ي/ی, ك/ک, ه/ہ/ھ ...) are unified.
* detect_script()  -> 'urdu' | 'arabic' | 'hindi' | 'latin' | 'mixed' | 'none'
* to_roman()       -> readable Roman (Latin-letter) copy of Urdu/Arabic/Hindi text (rule based).
* skeleton()       -> language-independent sound key used by the extreme fuzzy search. "گوہر",
                      "mohabbat", "muhabbat", "mohabat" all give the same key.
Pure Python, no extra packages.
"""
import re
import unicodedata

_DIAC = re.compile("[\u064B-\u065F\u0670\u06D6-\u06ED\u0610-\u061A\u200c-\u200f\u202a-\u202e\u0640\ufeff]")
_ARABIC_RANGE = re.compile("[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]")
_DEVA_RANGE = re.compile("[\u0900-\u097F]")
_LATIN_RANGE = re.compile("[A-Za-z]")

_UNIFY = {
    "ي": "ی", "ى": "ی", "ې": "ی", "ے": "ی", "ۓ": "ی", "ئ": "ی", "ێ": "ی",
    "ك": "ک", "ڪ": "ک",
    "ە": "ہ", "ه": "ہ", "ھ": "ہ", "ۃ": "ہ", "ۂ": "ہ", "ہ": "ہ",
    "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا",
    "ؤ": "و", "ۆ": "و", "ۇ": "و",
    "ڵ": "ل", "ݨ": "ن",
}
_UNIFY_RE = re.compile("[" + "".join(_UNIFY) + "]")
# for the readable Roman copy, ے (e) must stay different from ی (i)
_UNIFY_ROMAN = {k: v for k, v in _UNIFY.items() if k not in ("ے", "ۓ")}
_UNIFY_ROMAN_RE = re.compile("[" + "".join(_UNIFY_ROMAN) + "]")
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def normalize(text: str) -> str:
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text)           # presentation forms -> real letters, ﷲ -> الله
    t = _DIAC.sub("", t)
    t = _UNIFY_RE.sub(lambda m: _UNIFY[m.group(0)], t)
    t = t.translate(_DIGITS)
    t = unicodedata.normalize("NFC", t)
    t = re.sub(r"[ \t\u00a0]+", " ", t)
    return t.lower()


def detect_script(text: str) -> str:
    if not text:
        return "none"
    sample = text[:6000]
    a = len(_ARABIC_RANGE.findall(sample))
    d = len(_DEVA_RANGE.findall(sample))
    l = len(_LATIN_RANGE.findall(sample))
    tot = a + d + l
    if tot < 3:
        return "none"
    if a / tot > 0.6:
        n = normalize(sample)
        # Urdu-only letters (ٹ ڈ ڑ ں ہ گ پ چ ک ی) vs plain Arabic
        urdu_marks = len(re.findall("[ٹڈڑںگپچژکی]", n))
        return "urdu" if urdu_marks / max(1, a) > 0.15 else "arabic"
    if d / tot > 0.6:
        return "hindi"
    if l / tot > 0.8:
        return "latin"
    return "mixed"


def needs_roman(text: str) -> bool:
    return detect_script(text) in ("urdu", "arabic", "hindi", "mixed")


# ── Arabic-script -> Roman ───────────────────────────────────────────
_AR = {
    "ا": "a", "ب": "b", "پ": "p", "ت": "t", "ٹ": "t", "ث": "s", "ج": "j", "چ": "ch", "ح": "h",
    "خ": "kh", "د": "d", "ڈ": "d", "ذ": "z", "ر": "r", "ڑ": "r", "ز": "z", "ژ": "zh", "س": "s",
    "ش": "sh", "ص": "s", "ض": "z", "ط": "t", "ظ": "z", "ع": "", "غ": "gh", "ف": "f", "ق": "q",
    "ک": "k", "گ": "g", "ل": "l", "م": "m", "ن": "n", "ں": "n", "و": "o", "ہ": "h", "ی": "i",
    "ے": "e", "ۓ": "e", "ء": "", "ؔ": "", "،": ",", "؟": "?", "۔": ".", "؛": ";",
}
_AR_VOWELS = set("aoi")


# very common words whose Roman spelling cannot be guessed from the letters alone
_COMMON = {
    "ہے": "hai", "ہیں": "hain", "تھا": "tha", "تھی": "thi", "تھے": "the", "کا": "ka", "کی": "ki", "کے": "ke",
    "کو": "ko", "سے": "se", "میں": "mein", "پر": "par", "اور": "aur", "یہ": "yeh", "وہ": "woh", "تو": "to",
    "بھی": "bhi", "نہیں": "nahin", "نہ": "na", "کہ": "ke", "جو": "jo", "جی": "ji", "ہی": "hi", "ہو": "ho",
    "ہوں": "hoon", "ہم": "hum", "تم": "tum", "آپ": "aap", "مجھے": "mujhe", "کیا": "kya",
    "اللہ": "allah", "الله": "allah", "محمد": "muhammad", "رسول": "rasool", "نبی": "nabi", "صلی": "sallallahu",
    "خدا": "khuda", "دل": "dil", "عشق": "ishq", "محبت": "mohabbat", "سلام": "salam", "درود": "durood",
    "قرآن": "quran", "حدیث": "hadees", "ایک": "ek", "دو": "do", "کوئی": "koi", "کب": "kab", "کیوں": "kyun",
    "آقا": "aaqa", "مدینہ": "madina", "مکہ": "makkah", "ہر": "har", "اب": "ab", "جب": "jab", "تب": "tab",
    "اس": "is", "ان": "in", "ہمارا": "hamara", "تیرا": "tera", "میرا": "mera", "آج": "aaj", "کل": "kal",
}


_COMMON = {_UNIFY_ROMAN_RE.sub(lambda m: _UNIFY_ROMAN[m.group(0)], k): v for k, v in _COMMON.items()}


def _roman_word_ar(w: str) -> str:
    if w in _COMMON:
        return _COMMON[w]
    out = []
    i = 0
    while i < len(w):
        c = w[i]
        if c == "ہ" and out and w[i - 1:i] and i > 0 and w[i - 1] in "بپتٹجچدڈڑکگ" and i + 1 < len(w):
            out.append("h")                       # aspirated consonant (ھ) -> bh, ph, kh ...
            i += 1
            continue
        r = _AR.get(c)
        if r is None:
            out.append(c)
        else:
            out.append(r)
        i += 1
    # re-insert short vowels that Urdu script does not write: 'a' between consonant letters
    letters = out
    res = []
    for idx, tok in enumerate(letters):
        res.append(tok)
        if idx + 1 < len(letters):
            nxt = letters[idx + 1]
            cur_cons = bool(tok) and tok[-1] not in _AR_VOWELS and tok.isalpha()
            nxt_cons = bool(nxt) and nxt[0] not in _AR_VOWELS and nxt.isalpha()
            is_asp = nxt == "h" and tok in ("b", "p", "t", "j", "d", "k", "g", "ch")
            last_cluster = idx + 2 >= len(letters)
            if cur_cons and nxt_cons and not is_asp and not (last_cluster and idx > 0):
                res.append("a")
    s = "".join(res)
    s = re.sub(r"^o(?=[aeiou])", "w", s)
    s = re.sub(r"ii+", "i", s)
    s = re.sub(r"aa+", "a", s)
    if s.endswith("ah") and len(s) > 3:
        s = s[:-2] + "a"
    return s


# ── Devanagari -> Roman ──────────────────────────────────────────────
_DEVA_CONS = {
    "क": "k", "ख": "kh", "ग": "g", "घ": "gh", "ङ": "n", "च": "ch", "छ": "chh", "ज": "j", "झ": "jh",
    "ञ": "n", "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh", "ण": "n", "त": "t", "थ": "th", "द": "d",
    "ध": "dh", "न": "n", "प": "p", "फ": "f", "ब": "b", "भ": "bh", "म": "m", "य": "y", "र": "r",
    "ल": "l", "व": "v", "श": "sh", "ष": "sh", "स": "s", "ह": "h", "क़": "q", "ख़": "kh", "ग़": "gh",
    "ज़": "z", "ड़": "r", "ढ़": "rh", "फ़": "f",
}
_DEVA_VOW = {"अ": "a", "आ": "aa", "इ": "i", "ई": "ee", "उ": "u", "ऊ": "oo", "ऋ": "ri", "ए": "e",
             "ऐ": "ai", "ओ": "o", "औ": "au", "ऑ": "o"}
_DEVA_SIGN = {"ा": "aa", "ि": "i", "ी": "ee", "ु": "u", "ू": "oo", "ृ": "ri", "े": "e", "ै": "ai",
              "ो": "o", "ौ": "au", "ॉ": "o"}
_DEVA_MISC = {"ं": "n", "ँ": "n", "ः": "h", "।": ".", "॥": ".", "ऽ": "", "़": ""}
_DEVA_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")


def _roman_deva(text: str) -> str:
    t = unicodedata.normalize("NFC", text).translate(_DEVA_DIGITS)
    # precomposed nukta letters need to be decomposed for the table above
    t = unicodedata.normalize("NFD", t)
    t = t.replace("क\u093c", "क़").replace("ख\u093c", "ख़").replace("ग\u093c", "ग़").replace("ज\u093c", "ज़") \
         .replace("ड\u093c", "ड़").replace("ढ\u093c", "ढ़").replace("फ\u093c", "फ़")
    out = []
    i, n = 0, len(t)
    while i < n:
        c = t[i]
        if c in _DEVA_CONS:
            base = _DEVA_CONS[c]
            nxt = t[i + 1] if i + 1 < n else ""
            if nxt == "्":                          # virama: no vowel
                out.append(base)
                i += 2
                continue
            if nxt in _DEVA_SIGN:
                out.append(base + _DEVA_SIGN[nxt])
                i += 2
                continue
            # inherent 'a' -- dropped at the end of a word (Hindi schwa deletion)
            after = t[i + 1] if i + 1 < n else " "
            out.append(base if not (after in _DEVA_MISC and after != "ं") and (not ("\u0900" <= after <= "\u097f")) else base + "a")
            if not ("\u0900" <= after <= "\u097f"):
                pass
            else:
                pass
            i += 1
            continue
        if c in _DEVA_VOW:
            out.append(_DEVA_VOW[c])
        elif c in _DEVA_SIGN:
            out.append(_DEVA_SIGN[c])
        elif c in _DEVA_MISC:
            out.append(_DEVA_MISC[c])
        else:
            out.append(c)
        i += 1
    s = "".join(out)
    return re.sub(r"aa+", "aa", s)


def to_roman(text: str) -> str:
    """Rule-based readable Roman copy (works offline, instantly). Gemini can improve it later."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text)
    t = _DIAC.sub("", t)
    t = _UNIFY_ROMAN_RE.sub(lambda m: _UNIFY_ROMAN[m.group(0)], t)
    t = t.translate(_DIGITS)
    parts = re.split(r"(\s+)", t)
    out = []
    for p in parts:
        if not p or p.isspace():
            out.append(p)
        elif _ARABIC_RANGE.search(p):
            # split punctuation off, convert only letters
            out.append(re.sub(r"[\u0600-\u06FF\u0750-\u077F]+", lambda m: _roman_word_ar(m.group(0)), p))
        elif _DEVA_RANGE.search(p):
            out.append(_roman_deva(p))
        else:
            out.append(p)
    return "".join(out)


# ── Sound key (skeleton) for extreme fuzzy matching ──────────────────
_DIGRAPHS = [("sh", "S"), ("kh", "K"), ("gh", "K"), ("ch", "C"), ("th", "t"), ("dh", "t"), ("ph", "f"),
             ("bh", "b"), ("zh", "s"), ("jh", "s"), ("ck", "K"), ("qu", "K"), ("ng", "n")]
_CLASS = str.maketrans({"q": "K", "k": "K", "g": "K", "x": "K", "c": "K", "s": "s", "z": "s", "j": "s",
                        "t": "t", "d": "t", "p": "b", "b": "b", "f": "f", "v": "f", "w": "f",
                        "m": "m", "n": "n", "l": "l", "r": "r", "h": "h", "y": "y"})
_ROMAN_SRC = re.compile(r"[^a-zA-Z\u0600-\u06FF\u0900-\u097F ]+")


def skeleton(text: str, keep_spaces: bool = True) -> str:
    """Sound key: vowels dropped, similar consonants merged (k/q/g, s/z/j, t/d, b/p, f/v/w ...)."""
    if not text:
        return ""
    r = to_roman(normalize(text)) if (_ARABIC_RANGE.search(text) or _DEVA_RANGE.search(text)) else normalize(text)
    r = unicodedata.normalize("NFKD", r)
    r = "".join(ch for ch in r if not unicodedata.combining(ch)).lower()
    r = r.replace("'", "").replace("’", "").replace("-", " ")
    r = re.sub(r"[^a-z ]+", " ", r)
    words = []
    for w in r.split():
        for a, b in _DIGRAPHS:
            w = w.replace(a, b)
        w = re.sub(r"(?<=[a-z])w(?=[aeiou])", "", w) if False else w
        head = w[:1]
        rest = w[1:]
        # vowels (and non-initial y/w, final h) are silent in the key
        rest = re.sub(r"[aeiouwy]", "", rest)
        head = "" if head in "aeiou" else head
        w2 = (head + rest).translate(_CLASS)
        w2 = re.sub(r"h$", "", w2) if len(w2) > 1 else w2
        w2 = re.sub(r"(.)\1+", r"\1", w2)
        if w2:
            words.append(w2)
    return (" " if keep_spaces else "").join(words)


def words_of(text: str):
    return re.findall(r"[\w\u0600-\u06FF\u0900-\u097F]+", normalize(text))


if __name__ == "__main__":
    for s in ["محبت", "mohabbat", "muhabbat", "ﻧﺴﯿﻤﺎ ﺟﺎﻧﺐ ﺑﻄﺤﺎ ﮔﺰر ﮐﻦ", "nasima janib bathha guzar kun", "मस्त मस्त कलंदर", "mast mast qalandar"]:
        print(repr(s), "->", to_roman(s) if not s.isascii() else s, "|", skeleton(s))
