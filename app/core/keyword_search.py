"""
keyword_search.py -- "find every detail about these 5-10 words".

You give up to 10 keywords. For each one Recall searches the whole library with EXTREME fuzziness:
  * every spelling of the word that exists in your texts (Alam / Aalam / Alaam / the Urdu and Hindi spellings),
  * sound-alikes (fuzzy), words taught to Recall, and (optional) related words suggested by Gemini,
  * in the original texts AND in the Roman copies.
Nothing is cut at "top 5": every passage that mentions a keyword is returned (up to a generous cap), grouped by
keyword and by document, with the matching words highlighted.
"""
import re
import time
import sqlite3
import logging
from typing import Dict, List, Optional

from core import catalog
from core import lexicon
from core import textnorm

log = logging.getLogger("recall")
MAX_KEYWORDS = 10


def _related(keyword: str) -> List[str]:
    """Related words from Gemini (optional, cached)."""
    key = "rel:" + textnorm.normalize(keyword)
    hit = catalog.qcache_get(key)
    if hit is not None:
        return hit
    try:
        from ai import chat_engine
        import json
        raw = chat_engine.call_gemini_text_task(
            f'Give up to 6 words with the same or a very close meaning as "{keyword}", in Roman Urdu, Urdu script, Arabic '
            'and English, as people write them in spiritual / religious texts. Answer ONLY JSON: {"words": ["...", "..."]}',
            "You output only valid JSON.", raise_on_limit=True)
        raw = re.sub(r"^```\w*\n|\n```$", "", (raw or "").strip())
        words = [str(w) for w in json.loads(raw[raw.index("{"):raw.rindex("}") + 1]).get("words", [])][:6]
        catalog.qcache_set(key, words)
        return words
    except Exception as e:
        log.info(f"KEYWORDS related words skipped ({type(e).__name__})")
        return []


def _terms_for(keyword: str, extreme: bool, related: bool) -> List[str]:
    parts = [w for w in textnorm.words_of(keyword) if len(w) > 1]
    if not parts:
        return []
    out: List[str] = []
    for w in parts:
        out += lexicon.variants(w, extreme=extreme, limit=14 if extreme else 8)
        try:
            from core import learning
            out += learning.aliases_for(w)
        except Exception:
            pass
    if len(parts) > 1:                                  # a phrase keyword: keep the whole phrase as well
        out.append(" ".join(parts))
    if related:
        for r in _related(keyword):
            out += [r] + lexicon.variants(textnorm.normalize(r).split()[0], extreme=False, limit=4)[:3]
    return list(dict.fromkeys(t for t in out if t))


def _highlight(text: str, terms: List[str]) -> str:
    import html
    esc = html.escape(text)
    pats = sorted({re.escape(html.escape(t)) for t in terms if len(t) >= 2}, key=len, reverse=True)[:40]
    if not pats:
        return esc
    try:
        return re.sub("(" + "|".join(pats) + ")", r"<mark>\1</mark>", esc, flags=re.I)
    except re.error:
        return esc


def search(keywords: List[str], mode: str = "any", extreme: bool = True, related: bool = False,
           collection: str = "all", per_keyword: int = 150) -> Dict:
    """mode 'any': passages that mention at least one keyword; 'all': passages that mention every keyword."""
    t0 = time.time()
    kws = [k.strip() for k in keywords if k and k.strip()][:MAX_KEYWORDS]
    if not kws:
        return {"error": "Enter at least one keyword."}
    catalog._ensure_memory()
    c = catalog.conn()
    per_kw: Dict[str, Dict] = {}
    unit_hits: Dict[int, Dict] = {}
    for kw in kws:
        terms = _terms_for(kw, extreme, related)
        if not terms:
            per_kw[kw] = {"terms": [], "units": [], "count": 0}
            continue
        toks = []
        for t in terms[:50]:
            t = t.replace('"', "")
            if " " in t:
                toks.append(f'"{t}"')
            else:
                toks.append(f'"{t}"*' if len(t) >= 4 else f'"{t}"')
        ids = []
        try:
            rows = c.execute("SELECT rowid FROM unit_fts WHERE unit_fts MATCH ? LIMIT 4000", (" OR ".join(toks),)).fetchall()
            ids = [r[0] for r in rows]
        except sqlite3.OperationalError as e:
            log.info(f"KEYWORDS full-text query failed for {kw!r}: {e}")
        # sound-alike passages the spelling variants did not catch (extreme)
        if extreme and catalog.HAS_FUZZ and len(textnorm.skeleton(kw, keep_spaces=False)) >= 4:
            from rapidfuzz import fuzz, process
            qs = textnorm.skeleton(kw)
            with catalog._mem_lock:
                skel, sunit = catalog._skel, catalog._skel_unit
            for _t, sc, idx in process.extract(qs, skel, scorer=fuzz.partial_ratio, score_cutoff=92, limit=400):
                ids.append(sunit[idx])
        ids = list(dict.fromkeys(ids))
        per_kw[kw] = {"terms": terms[:14], "units": ids, "count": len(ids)}
        for uid in ids:
            unit_hits.setdefault(uid, {"kws": set()})["kws"].add(kw)
    if mode == "all" and len(kws) > 1:
        keep = {uid for uid, v in unit_hits.items() if len(v["kws"]) == len(kws)}
    else:
        keep = set(unit_hits)
    # build result groups: keyword -> documents -> passages
    cache: Dict = {}
    groups = []
    total_passages = 0
    for kw in kws:
        ids = [u for u in per_kw[kw]["units"] if u in keep][:per_keyword * 3]
        docs: Dict[int, Dict] = {}
        for i in range(0, len(ids), 300):
            part = ids[i:i + 300]
            q = (f"SELECT u.id, u.doc_id, u.l0, u.l1, u.page FROM units u WHERE u.id IN ({','.join('?' * len(part))})")
            for u in c.execute(q, part):
                d = catalog._doc_info(c, u["doc_id"], cache)
                if not d or (collection != "all" and d["collection"] != collection):
                    continue
                entry = docs.setdefault(u["doc_id"], {"doc": d, "passages": []})
                entry["passages"].append((u["id"], u["l0"], u["l1"], u["page"]))
        out_docs = []
        shown = 0
        for did, ent in sorted(docs.items(), key=lambda kv: -len(kv[1]["passages"])):
            plist = []
            for (uid, l0, l1, page) in sorted(ent["passages"], key=lambda p: p[1])[:12]:
                if shown >= per_keyword:
                    break
                text, _a, _b = catalog.window(did, l0, l1, max_chars=700, up=2)
                plist.append({"page": page, "html": _highlight(text, per_kw[kw]["terms"] + [kw]),
                              "text": text})
                shown += 1
            out_docs.append({"title": ent["doc"]["title"], "collection": ent["doc"]["collection"],
                             "author": ent["doc"].get("author", ""), "filename": ent["doc"]["filename"],
                             "count": len(ent["passages"]), "passages": plist})
        total_passages += sum(d["count"] for d in out_docs)
        groups.append({"keyword": kw, "terms": per_kw[kw]["terms"], "passage_count": sum(d["count"] for d in out_docs),
                       "document_count": len(out_docs), "documents": out_docs})
    log.info(f"KEYWORDS {kws} mode={mode} extreme={extreme} related={related}: {total_passages} passage(s) in "
             f"{time.time() - t0:.1f}s")
    return {"success": True, "keywords": kws, "mode": mode, "groups": groups, "total_passages": total_passages,
            "seconds": round(time.time() - t0, 1)}


def as_chat_text(res: Dict) -> str:
    """Plain-text form that is stored in the chat (the rich card is rendered from meta)."""
    lines = [f"**Keyword search** ({res['mode']}): " + ", ".join(res["keywords"])]
    for g in res["groups"]:
        lines.append(f"- **{g['keyword']}**: {g['passage_count']} passage(s) in {g['document_count']} document(s)")
    return "\n".join(lines)
