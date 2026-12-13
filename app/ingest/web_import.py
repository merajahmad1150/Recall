"""
web_import.py -- paste a website address; Recall reads the whole site and stores it in its own database.

  pages / blogs / articles  -> one text document each (headings kept), in the collection "Web - <site>"
  images                    -> Recall's image library (alt text and the page address are kept)
  documents (PDF, DOCX ...) -> downloaded and stored; DOCX/PPTX/XLSX text is extracted too
  videos                    -> every video link found is listed in one document "Videos - <site>"; YouTube /
                               direct videos can also be transcribed (optional, slow on this PC)

Afterwards every question is answered from the LOCAL copy, and answers can cite the page address.
Polite by default: same site only, robots.txt respected, a short pause between requests, size limits.
Pages are saved through the ledger, so a saved page is never lost; running it again only updates changed pages.
"""
import os
import re
import time
import hashlib
import ipaddress
import logging
import socket
import urllib.robotparser
from collections import deque
from urllib.parse import urljoin, urlparse, urldefrag, parse_qsl, urlencode

import requests

from utils import paths
from utils import util_names
from ingest import import_jobs
from ingest import file_ingest

log = logging.getLogger("recall")
UA = "Mozilla/5.0 (compatible; RecallBot/1.0; personal knowledge base)"
DOC_EXT = (".pdf", ".docx", ".pptx", ".xlsx", ".csv", ".txt", ".rtf", ".doc", ".xls", ".ppt", ".odt", ".epub", ".zip")
VIDEO_HOSTS = ("youtube.com", "youtu.be", "vimeo.com", "dailymotion.com", "facebook.com/watch", "rumble.com")
TRACKING = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid", "ref"}
DEFAULTS = {"max_pages": 300, "max_depth": 6, "delay": 0.6, "images": True, "documents": True, "videos": True,
            "transcribe_videos": False, "max_videos": 10, "respect_robots": True, "include_subdomains": False,
            "max_images": 500, "allow_private": False}


def _norm(url: str) -> str:
    url, _ = urldefrag(url.strip())
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k.lower() not in TRACKING]
    path = re.sub(r"/{2,}", "/", p.path) or "/"
    return p._replace(path=path, query=urlencode(q), fragment="").geturl()


def _host_ok(host: str, base_host: str, subdomains: bool) -> bool:
    host, base_host = host.lower(), base_host.lower()
    strip = lambda h: h[4:] if h.startswith("www.") else h
    host, base_host = strip(host), strip(base_host)
    return host == base_host or (subdomains and host.endswith("." + base_host))


def _is_private(host: str) -> bool:
    try:
        for info in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return True
    except Exception:
        return False
    return False


def _slug(url: str) -> str:
    """A readable name that is UNIQUE per address. (The old version cut the percent-encoded Urdu address after
    60 characters, so different pages got the same name and overwrote each other.)"""
    from urllib.parse import unquote
    from core import textnorm
    p = urlparse(url)
    raw = unquote(p.path.strip("/") or "home") + ((" " + unquote(p.query)) if p.query else "")
    if textnorm.needs_roman(raw):
        raw = textnorm.to_roman(textnorm.normalize(raw))
    s = re.sub(r"[^A-Za-z0-9]+", "_", raw).strip("_")[:48] or "page"
    return f"{s}_{hashlib.sha1(url.encode('utf-8')).hexdigest()[:8]}"


# ── HTML -> text with structure ──────────────────────────────────────
def extract_page(html: str, base_url: str) -> dict:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.string.strip() if soup.title and soup.title.string else "") or ""
    meta = {}
    for m in soup.find_all("meta"):
        k = (m.get("property") or m.get("name") or "").lower()
        if k in ("og:title", "description", "og:description", "author", "article:published_time", "og:image"):
            meta[k] = (m.get("content") or "").strip()
    if not title:
        title = meta.get("og:title", "")
    links, images, videos, docs = [], [], [], []
    for a in soup.find_all("a", href=True):
        u = _norm(urljoin(base_url, a["href"]))
        if u.startswith("http"):
            links.append(u)
            low = urlparse(u).path.lower()
            if low.endswith(DOC_EXT):
                docs.append((u, a.get_text(" ", strip=True)))
            if any(h in u for h in VIDEO_HOSTS) and ("watch" in u or "youtu.be" in u or "vimeo.com/" in u):
                videos.append(u)
            if low.endswith((".mp4", ".webm", ".mov", ".mkv", ".m4v", ".mp3", ".wav", ".m4a")):
                videos.append(u)
    for im in soup.find_all("img"):
        src = im.get("src") or im.get("data-src") or im.get("data-lazy-src")
        if not src and im.get("srcset"):
            src = im["srcset"].split(",")[-1].strip().split(" ")[0]
        if src and not src.startswith("data:"):
            images.append((urljoin(base_url, src), (im.get("alt") or im.get("title") or "").strip()))
    if meta.get("og:image"):
        images.append((urljoin(base_url, meta["og:image"]), "og:image"))
    for v in soup.find_all(["video", "source", "iframe", "embed"]):
        src = v.get("src") or v.get("data-src")
        if src:
            u = urljoin(base_url, src)
            if v.name == "iframe" and not any(h in u for h in VIDEO_HOSTS):
                continue
            if v.name == "source" and v.parent is not None and v.parent.name == "picture":
                continue
            videos.append(u)
    for t in soup(["script", "style", "noscript", "svg", "template"]):
        t.decompose()
    main = soup.find("main") or soup.find("article") or soup.find(attrs={"role": "main"}) or soup.body or soup
    for t in main.find_all(["nav", "footer", "aside", "form", "header"]):
        if len(t.get_text(" ", strip=True)) < 400:          # menus / cookie bars; keep big "header" sections
            t.decompose()
    out = []
    for el in main.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "blockquote", "pre", "tr", "dt", "dd", "figcaption"]):
        if el.find(["p", "li", "tr"]) and el.name not in ("tr",):
            continue
        txt = el.get_text(" ", strip=True) if el.name != "tr" else " | ".join(
            c.get_text(" ", strip=True) for c in el.find_all(["th", "td"]))
        txt = re.sub(r"[ \t\u00a0]+", " ", txt).strip()
        if not txt:
            continue
        if el.name.startswith("h") and len(el.name) == 2:
            out.append("\n" + "#" * int(el.name[1]) + " " + txt + "\n")
        elif el.name == "li":
            out.append("- " + txt)
        else:
            out.append(txt + "\n")
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
    if len(body) < 120:                                       # fall back to all visible text
        body = re.sub(r"\n{3,}", "\n\n", main.get_text("\n", strip=True))
    return {"title": title, "meta": meta, "body": body, "links": links, "images": images,
            "videos": list(dict.fromkeys(videos)), "docs": docs}


# ── the crawl ────────────────────────────────────────────────────────
def run(job: import_jobs.Job) -> None:
    p = dict(DEFAULTS, **{k: v for k, v in job.params.items() if v is not None})
    start_url = _norm(job.params["url"] if "://" in job.params["url"] else "https://" + job.params["url"])
    base = urlparse(start_url)
    host = base.netloc
    collection = job.params.get("collection") or ("Web - " + re.sub(r"^www\.", "", host).replace(".", "-").replace(":", "-"))
    collection = util_names.ascii_name(collection, default_prefix="web") or "Web"
    if not p["allow_private"] and _is_private(base.hostname or ""):
        raise RuntimeError("That address points to this computer or a private network, which is blocked for safety "
                           "(tick 'allow local network' if you really mean it).")
    _URL_INDEX.pop(collection, None)
    sess = requests.Session()
    sess.headers.update({"User-Agent": UA, "Accept-Language": "en,ur;q=0.8,ar;q=0.6,hi;q=0.5"})
    rp = None
    sitemaps = []
    if p["respect_robots"]:
        try:
            rp = urllib.robotparser.RobotFileParser()
            r = sess.get(f"{base.scheme}://{host}/robots.txt", timeout=15)
            if r.status_code == 200:
                rp.parse(r.text.splitlines())
                sitemaps = rp.site_maps() or []
            else:
                rp = None
        except Exception as e:
            job.say(f"robots.txt could not be read ({type(e).__name__}); continuing", "warning")
            rp = None
    queue = deque([(start_url, 0)])
    seen = {start_url}
    for sm in (sitemaps or [f"{base.scheme}://{host}/sitemap.xml"]):
        try:
            for u in _read_sitemap(sess, sm, job, depth=0):
                u = _norm(u)
                if u not in seen and _host_ok(urlparse(u).netloc, host, p["include_subdomains"]):
                    seen.add(u)
                    queue.append((u, 1))
        except Exception:
            pass
    if len(queue) > 1:
        job.say(f"sitemap gave {len(queue) - 1} address(es)")
    done_imgs, site_videos, site_docs = set(), {}, set()
    page_no = 0
    while queue and page_no < p["max_pages"]:
        job.check_cancel()
        url, depth = queue.popleft()
        if rp is not None and not rp.can_fetch(UA, url):
            job.count("blocked_by_robots")
            continue
        try:
            time.sleep(p["delay"])
            r = sess.get(url, timeout=30, stream=True)
        except Exception as e:
            job.count("errors")
            job.say(f"{url} -> {type(e).__name__}", "warning")
            continue
        ct = (r.headers.get("Content-Type") or "").lower()
        if r.status_code != 200:
            job.count("errors")
            job.say(f"{url} -> HTTP {r.status_code}", "warning")
            r.close()
            continue
        path_low = urlparse(url).path.lower()
        if "text/html" not in ct and "application/xhtml" not in ct:
            # a document / image / media file linked directly
            if p["documents"] and (path_low.endswith(DOC_EXT) or "pdf" in ct or "officedocument" in ct):
                _download_doc(r, url, collection, job, sess)
            else:
                r.close()
            continue
        raw = b""
        for chunk in r.iter_content(65536):
            raw += chunk
            if len(raw) > 15 * 1024 * 1024:
                break
        r.close()
        try:
            html = raw.decode(r.encoding or r.apparent_encoding or "utf-8", errors="replace")
        except Exception:
            html = raw.decode("utf-8", errors="replace")
        page_no += 1
        try:
            pg = extract_page(html, url)
        except Exception as e:
            job.count("errors")
            job.say(f"{url} could not be read: {type(e).__name__}: {e}", "warning")
            continue
        text = pg["body"]
        if len(text) < 80:
            job.count("empty_pages")
            job.say(f"{page_no}. {url} has almost no text (a JavaScript-only page?); skipped", "warning")
        else:
            doc = _page_document(url, pg)
            name = _slug(url)
            if _save_page(collection, name, doc, url, pg["title"], job):
                job.count("pages")
            job.say(f"{page_no}/{p['max_pages']}  {url}  -> {len(text)} characters, {len(pg['images'])} image(s), "
                    f"{len(pg['videos'])} video link(s), {len(pg['docs'])} document link(s)")
        for v in pg["videos"]:
            site_videos.setdefault(v, url)
        if p["images"]:
            for src, alt in pg["images"]:
                if len(done_imgs) >= p["max_images"]:
                    break
                if src in done_imgs:
                    continue
                done_imgs.add(src)
                _download_image(sess, src, alt, url, job)
        if p["documents"]:
            for du, label in pg["docs"]:
                if du not in site_docs and _host_ok(urlparse(du).netloc, host, True):
                    site_docs.add(du)
                    if len(site_docs) <= 400:
                        queue.append((du, depth + 1))
        if depth < p["max_depth"]:
            for lk in pg["links"]:
                if lk in seen:
                    continue
                if not _host_ok(urlparse(lk).netloc, host, p["include_subdomains"]):
                    continue
                if urlparse(lk).path.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".css", ".js", ".ico", ".mp4", ".mp3", ".zip")):
                    continue
                seen.add(lk)
                queue.append((lk, depth + 1))
    if queue and page_no >= p["max_pages"]:
        job.say(f"stopped at the limit of {p['max_pages']} pages; {len(queue)} address(es) were not visited "
                f"(raise the page limit to continue)", "warning")
    job.counters["images"] = job.counters.get("images", 0)
    if site_videos:
        _save_video_list(collection, host, site_videos, job)
        if p["videos"] and p["transcribe_videos"]:
            _transcribe_videos(list(site_videos)[:p["max_videos"]], collection, job)
    job.summary = (f"{job.counters.get('pages', 0)} page(s), {job.counters.get('images', 0)} image(s), "
                   f"{job.counters.get('documents', 0)} document(s), {len(site_videos)} video link(s) "
                   f"saved to collection '{collection}'. You can now ask questions about this site.")
    job.say(job.summary)


def _read_sitemap(sess, url, job, depth):
    if depth > 2:
        return []
    r = sess.get(url, timeout=20)
    if r.status_code != 200:
        return []
    locs = re.findall(r"<loc>\s*(.*?)\s*</loc>", r.text, re.S)
    out = []
    for u in locs:
        if u.lower().endswith(".xml") or "sitemap" in u.lower() and u.lower().endswith((".xml.gz",)):
            out += _read_sitemap(sess, u, job, depth + 1)
        else:
            out.append(u)
    return out[:3000]


def _page_document(url: str, pg: dict) -> str:
    head = [f"Title: {pg['title'] or url}", f"Source: {url}", f"Saved: {time.strftime('%Y-%m-%d')}"]
    for k, label in (("author", "Author"), ("article:published_time", "Published")):
        if pg["meta"].get(k):
            head.append(f"{label}: {pg['meta'][k]}")
    parts = ["\n".join(head), "", pg["body"]]
    alts = [a for _s, a in pg["images"] if a and a != "og:image"]
    if alts:
        parts += ["", "Images on this page:"] + [f"- {a}" for a in dict.fromkeys(alts)][:40]
    if pg["videos"]:
        parts += ["", "Videos on this page:"] + [f"- {v}" for v in pg["videos"]]
    if pg["docs"]:
        parts += ["", "Documents linked from this page:"] + [f"- {l or os.path.basename(u)}: {u}" for u, l in pg["docs"]][:40]
    return "\n".join(parts) + "\n"


def _existing_by_url(collection: str) -> dict:
    """{source address: file name} of pages already saved in this collection (older imports included)."""
    out = {}
    d = os.path.join(paths.COLLECTIONS_DIR, collection)
    if not os.path.isdir(d):
        return out
    for fn in os.listdir(d):
        if fn.lower().endswith(".txt"):
            try:
                with open(os.path.join(d, fn), "r", encoding="utf-8", errors="ignore") as f:
                    head = f.read(600)
                m = re.search(r"^Source:\s*(\S+)", head, re.M)
                if m:
                    out[m.group(1)] = fn
            except OSError:
                continue
    return out


_URL_INDEX: dict = {}


def _save_page(collection: str, name: str, doc: str, url: str, title: str, job) -> bool:
    from core import search as S
    col_dir = os.path.join(paths.COLLECTIONS_DIR, collection)
    idx = _URL_INDEX.setdefault(collection, None)
    if idx is None:
        idx = _URL_INDEX[collection] = _existing_by_url(collection)
    fname = idx.get(url) or util_names.ascii_filename(name + ".txt", default_prefix="page")
    base = os.path.splitext(fname)[0]
    path = os.path.join(col_dir, fname)
    if os.path.exists(path):
        old = open(path, "r", encoding="utf-8", errors="ignore").read()
        body_old = re.sub(r"^Saved: .*$", "", old, flags=re.M)
        body_new = re.sub(r"^Saved: .*$", "", doc, flags=re.M)
        if body_old == body_new:
            job.count("unchanged")
            return False
        job.say(f"   updated page (the previous text is kept in the ledger): {fname}")
    file_ingest._write_meta(collection, fname, title or url, url, "website")
    ok = S.add_document(collection, base, doc, source="web-import")
    if ok:
        idx[url] = fname
    return ok


def _download_image(sess, src, alt, page_url, job) -> None:
    try:
        job.check_cancel()
        r = sess.get(src, timeout=30, stream=True, headers={"Referer": page_url})
        ct = (r.headers.get("Content-Type") or "").lower()
        if r.status_code != 200 or not ct.startswith("image/") or "svg" in ct:
            r.close()
            return
        data = b""
        for ch in r.iter_content(65536):
            data += ch
            if len(data) > 20 * 1024 * 1024:
                break
        r.close()
        if len(data) < 4096:                                  # icons / tracking pixels
            return
        ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}.get(ct.split(";")[0], ".jpg")
        h = hashlib.sha1(data).hexdigest()[:10]
        host = re.sub(r"[^a-z0-9]+", "_", urlparse(page_url).netloc.lower()).strip("_")[:30]
        fname = f"web_{host}_{h}{ext}"
        from ingest import images
        if os.path.exists(os.path.join(images.IMAGES_DIR, fname)):
            return
        tmp = os.path.join(paths.TEMP_DIR, fname)
        os.makedirs(paths.TEMP_DIR, exist_ok=True)
        with open(tmp, "wb") as f:
            f.write(data)
        res = images.save_image_from_path(tmp, fname, note=f"From {page_url}. {alt}".strip())
        try:
            os.remove(tmp)
        except OSError:
            pass
        if res.get("success"):
            job.count("images")
    except import_jobs.Cancelled:
        raise
    except Exception as e:
        job.say(f"   image {src[:80]} skipped ({type(e).__name__})", "debug")


def _download_doc(r, url, collection, job, sess) -> None:
    try:
        name = os.path.basename(urlparse(url).path) or "document"
        tmp_dir = os.path.join(paths.TEMP_DIR, "web_" + hashlib.sha1(url.encode()).hexdigest()[:8])
        os.makedirs(tmp_dir, exist_ok=True)
        tmp = os.path.join(tmp_dir, name)
        size = 0
        with open(tmp, "wb") as f:
            for ch in r.iter_content(65536):
                size += len(ch)
                if size > 150 * 1024 * 1024:
                    break
                f.write(ch)
        r.close()
        res = file_ingest.ingest_file(tmp, collection, source_url=url, say=job.say)
        if res["ok"] and "already" in res["note"]:
            job.count("unchanged")
        else:
            job.count("documents" if res["ok"] else "errors")
        job.say(f"document {name} -> {res['kind']}: {res['note']}", "info" if res["ok"] else "warning")
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception as e:
        job.say(f"document {url} failed: {type(e).__name__}: {e}", "warning")


def _save_video_list(collection: str, host: str, vids: dict, job) -> None:
    from core import search as S
    lines = [f"Title: Videos found on {host}", f"Source: https://{host}", f"Saved: {time.strftime('%Y-%m-%d')}", ""]
    for v, page in vids.items():
        lines.append(f"- {v}   (found on {page})")
    S.add_document(collection, "Videos list", "\n".join(lines) + "\n", source="web-import")
    job.say(f"{len(vids)} video link(s) listed in the document 'Videos list'")


def _transcribe_videos(urls, collection: str, job) -> None:
    from ingest import media_ingest
    for i, u in enumerate(urls, 1):
        job.check_cancel()
        job.say(f"video {i}/{len(urls)}: {u}")
        try:
            r = media_ingest.ingest_link(u, collection)
            job.count("videos_transcribed" if r.get("success") else "videos_failed")
            job.say(f"   -> {'saved' if r.get('success') else r.get('error')}", "info" if r.get("success") else "warning")
        except Exception as e:
            job.say(f"   -> failed: {type(e).__name__}: {e}", "warning")
