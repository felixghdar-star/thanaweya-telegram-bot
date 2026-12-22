import os
import re
import io
import json
import time
import html
import random
import hashlib
import logging
import threading
import mimetypes
import concurrent.futures
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse, unquote, parse_qsl, urlencode
from datetime import datetime

import requests
import feedparser
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DOWNLOADS_DIR = DATA_DIR / "downloads"
SEEN_PATH = DATA_DIR / "seen.json"
LATEST_PATH = DATA_DIR / "latest.json"
STATE_PATH = DATA_DIR / "state.json"
HASHES_PATH = DATA_DIR / "hashes.json"
SOURCE_STATS_PATH = DATA_DIR / "source_stats.json"
STORAGE_INDEX_PATH = DATA_DIR / "storage_index.json"
LOG_PATH = DATA_DIR / "bot.log"
SOURCES_PATH = BASE_DIR / "sources.json"
ENV_PATH = BASE_DIR / ".env"

DEFAULT_CHAT_ID = "9262295366"
DEFAULT_STORAGE_CHAT_ID = "-1005616696724"

DATA_DIR.mkdir(exist_ok=True)
DOWNLOADS_DIR.mkdir(exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("thanaweya-bot")

BTN_CHECK = "🔍 فحص الآن"
BTN_ARCHIVE = "📦 القديم والجديد"
BTN_FILES = "📄 آخر الملفات"
BTN_SOURCES = "🗂️ المصادر"
BTN_STATUS = "📊 الحالة"
BTN_STORAGE = "☁️ قناة التخزين"

ALL_BUTTONS = [BTN_CHECK, BTN_ARCHIVE, BTN_FILES, BTN_SOURCES, BTN_STATUS, BTN_STORAGE]

MAIN_KEYBOARD = {
    "keyboard": [
        [BTN_CHECK, BTN_ARCHIVE],
        [BTN_FILES, BTN_SOURCES],
        [BTN_STATUS, BTN_STORAGE],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
    "selective": False,
}

ARCHIVE_PER_PAGE = 5
FILE_COUNT_OPTIONS = [5, 10, 20]

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf;q=0.8,*/*;q=0.7",
    "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
}

PDF_HINTS = (
    ".pdf",
    "drive.google.com/file/d/",
    "drive.google.com/open?id=",
    "docs.google.com/document/d/",
    "export=download",
    "download=1",
    "dl=1",
    "mediafire.com/file/",
    "/download/",
)

RAW_PDF_URL_RE = re.compile(r"https?://[^\s\"'<>()\\]+\.pdf(?:\?[^\s\"'<>()\\]*)?", re.I)

SITEMAP_CANDIDATES = (
    "/sitemap.xml",
    "/sitemap_index.xml",
    "/wp-sitemap.xml",
    "/post-sitemap.xml",
    "/page-sitemap.xml",
)

MAX_SITEMAP_CHILDREN = 8
MAX_SITEMAP_URLS = 120
NET_SEMAPHORE = threading.Semaphore(3)
STORAGE_LOCK = threading.Lock()


def load_env_file(path: Path):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip().lstrip("\ufeff")
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip().lstrip("\ufeff"), v.strip())


def env(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        logger.warning("Could not read JSON %s: %s", path.name, exc)
        return default


def save_json(path: Path, data):
    try:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.exception("Could not write JSON %s: %s", path.name, exc)


def safe_text(s) -> str:
    return " ".join(str(s or "").split()).strip()


def esc(s) -> str:
    return html.escape(safe_text(s), quote=True)


def make_id(*parts):
    raw = "||".join(parts).encode("utf-8", errors="ignore")
    return hashlib.sha256(raw).hexdigest()


def domain_of(url: str) -> str:
    p = urlparse(url or "")
    return f"{p.scheme}://{p.netloc}" if p.netloc else ""


def is_pdf_bytes(data: bytes) -> bool:
    head = (data or b"")[:1024].lstrip()
    return head.startswith(b"%PDF-")


def is_pdf_link(url: str) -> bool:
    u = (url or "").lower().split("?", 1)[0]
    return u.endswith(".pdf") or any(h in (url or "").lower() for h in PDF_HINTS[1:])


def normalize_sources(raw):
    if isinstance(raw, dict) and isinstance(raw.get("sources"), list):
        out = []
        for idx, s in enumerate(raw["sources"], 1):
            if not isinstance(s, dict) or not s.get("url"):
                continue
            stype = str(s.get("type", "html_pdf")).strip().lower()
            if stype not in ("rss", "sitemap", "html_pdf", "auto_discover"):
                stype = "auto_discover"
            out.append(
                {
                    "name": safe_text(s.get("name") or f"المصدر {idx}"),
                    "url": str(s["url"]).strip(),
                    "type": stype,
                    "category": safe_text(s.get("category") or "عام"),
                    "enabled": bool(s.get("enabled", True)),
                    "link_selector": str(s.get("link_selector") or "a[href]"),
                    "pdf_only": bool(s.get("pdf_only", True)) if stype == "html_pdf" else False,
                    "notes": safe_text(s.get("notes") or ""),
                }
            )
        return out

    out = []
    for idx, f in enumerate((raw.get("rss_feeds") or []) if isinstance(raw, dict) else [], 1):
        if isinstance(f, dict) and f.get("url"):
            out.append(
                {
                    "name": safe_text(f.get("name") or f"RSS {idx}"),
                    "url": str(f["url"]).strip(),
                    "type": "rss",
                    "category": safe_text(f.get("category") or "عام"),
                    "enabled": bool(f.get("enabled", True)),
                    "link_selector": "a[href]",
                    "pdf_only": False,
                }
            )
    for idx, p in enumerate((raw.get("pages") or []) if isinstance(raw, dict) else [], 1):
        if isinstance(p, dict) and p.get("url"):
            out.append(
                {
                    "name": safe_text(p.get("name") or f"صفحة {idx}"),
                    "url": str(p["url"]).strip(),
                    "type": "html_pdf",
                    "category": safe_text(p.get("category") or "عام"),
                    "enabled": bool(p.get("enabled", True)),
                    "link_selector": str(p.get("link_selector") or "a[href]"),
                    "pdf_only": bool(p.get("pdf_only", True)),
                }
            )
    return out


def load_sources_and_settings():
    raw = load_json(SOURCES_PATH, {"settings": {}, "sources": []})
    settings = raw.get("settings") if isinstance(raw, dict) and isinstance(raw.get("settings"), dict) else {}
    defaults = {
        "max_depth": 1,
        "max_article_links_per_source": 15,
        "max_new_items_per_source": 10,
        "request_delay_seconds": 1.5,
        "max_pdf_mb": 45,
    }
    defaults.update(settings)
    return normalize_sources(raw), defaults


def load_seen():
    data = load_json(SEEN_PATH, {"ids": []})
    if not isinstance(data, dict):
        return {"ids": []}
    ids = data.get("ids", [])
    if not isinstance(ids, list):
        ids = []
    return {"ids": ids}


def save_seen(seen):
    save_json(SEEN_PATH, seen)


def load_latest():
    data = load_json(LATEST_PATH, {"items": []})
    items = data.get("items", []) if isinstance(data, dict) else []
    if not isinstance(items, list):
        items = []
    return {"items": items}


def save_latest(latest):
    save_json(LATEST_PATH, latest)


def load_hashes():
    data = load_json(HASHES_PATH, {"hashes": {}})
    if not isinstance(data, dict) or not isinstance(data.get("hashes"), dict):
        return {"hashes": {}}
    return {"hashes": dict(data["hashes"])}


def save_hashes(hashes):
    save_json(HASHES_PATH, hashes)


def load_source_stats():
    data = load_json(SOURCE_STATS_PATH, {"sources": {}})
    if not isinstance(data, dict) or not isinstance(data.get("sources"), dict):
        return {"sources": {}}
    return {"sources": dict(data["sources"])}


def save_source_stats(stats):
    save_json(SOURCE_STATS_PATH, stats)


def load_storage_index():
    """Index mapping sha256 + normalized key/url -> Telegram storage file details."""
    data = load_json(STORAGE_INDEX_PATH, {})
    if not isinstance(data, dict):
        data = {}
    index = {"by_sha256": {}, "by_key": {}, "by_url": {}}
    if isinstance(data.get("by_sha256"), dict):
        index["by_sha256"] = {
            k: dict(v) for k, v in data["by_sha256"].items() if isinstance(v, dict)
        }
    else:
        for k, v in data.items():
            if isinstance(v, dict) and (v.get("file_id") or v.get("message_id")):
                index["by_sha256"][k] = dict(v)
    if isinstance(data.get("by_key"), dict):
        index["by_key"] = {k: dict(v) for k, v in data["by_key"].items() if isinstance(v, dict)}
    if isinstance(data.get("by_url"), dict):
        index["by_url"] = {k: dict(v) for k, v in data["by_url"].items() if isinstance(v, dict)}
    for digest, entry in index["by_sha256"].items():
        entry.setdefault("sha256", digest)
        if entry.get("key"):
            index["by_key"][entry["key"]] = entry
        if entry.get("normalized_url"):
            index["by_url"][entry["normalized_url"]] = entry
    return index


def save_storage_index(index):
    save_json(STORAGE_INDEX_PATH, index)


def make_storage_link(chat_id, message_id) -> str:
    if not message_id:
        return ""
    cid = str(chat_id or "").strip()
    if cid.startswith("-100"):
        cid = cid[4:]
    return f"https://t.me/c/{cid}/{message_id}" if cid else ""


def sha256_of_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def tg_error_kind(text) -> str:
    t = str(text or "")
    low = t.lower()
    if "chat_not_found" in low or "chat not found" in low:
        return "CHAT_NOT_FOUND"
    if "need administrator rights" in low or "not enough rights" in low or "need admin" in low:
        return "NEED_ADMIN_RIGHTS"
    if "message is not modified" in low:
        return "MESSAGE_NOT_MODIFIED"
    if "query is too old" in low:
        return "QUERY_TOO_OLD"
    if "wrong file identifier" in low or "invalid file_id" in low or "file_id_invalid" in low:
        return "WRONG_FILE_ID"
    if re.search(r"telegram \w+ error 400", low) or "bad request" in low:
        return "BAD_REQUEST_400"
    if re.search(r"telegram \w+ error 403", low) or "forbidden" in low:
        return "FORBIDDEN_403"
    return "OTHER"


def log_tg_error(context: str, exc):
    msg = str(exc or "")
    kind = tg_error_kind(msg)
    if kind in ("MESSAGE_NOT_MODIFIED", "QUERY_TOO_OLD"):
        logger.info("TELEGRAM_SKIP kind=%s context=%s detail=%s", kind, context, msg[:300])
    else:
        logger.warning("TELEGRAM_ERROR kind=%s context=%s detail=%s", kind, context, msg[:400])
    return kind


def load_state():
    default = {
        "last_update_id": 0,
        "archive_mode": "all",
        "archive_page": 0,
        "files_count": 5,
        "files_page": 0,
    }
    data = load_json(STATE_PATH, default)
    if not isinstance(data, dict):
        return default
    merged = dict(default)
    merged.update(data)
    try:
        merged["last_update_id"] = int(merged.get("last_update_id", 0) or 0)
    except (TypeError, ValueError):
        merged["last_update_id"] = 0
    return merged


def save_state(state):
    save_json(STATE_PATH, state)


WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_filename(name: str, max_len: int = 60) -> str:
    name = safe_text(name)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", "_", name)
    name = name.strip(" ._")
    if not name or name.upper().split(".")[0] in WINDOWS_RESERVED:
        name = "file"
    return name[:max_len].rstrip(" ._")


def build_pdf_filename(category: str, source: str, title: str) -> str:
    date_part = datetime.now().strftime("%Y-%m-%d")
    cat = sanitize_filename(category or "عام", max_len=25)
    src = sanitize_filename(source or "مصدر", max_len=30)
    ttl = sanitize_filename(title or "ملف", max_len=55)
    return f"{cat}_{src}_{ttl}_{date_part}.pdf"[:170]


def unique_path(dest_dir: Path, filename: str) -> Path:
    if not filename.lower().endswith(".pdf"):
        filename += ".pdf"
    p = dest_dir / filename
    if not p.exists():
        return p
    stem, suffix = p.stem, p.suffix
    for i in range(1, 1000):
        cand = dest_dir / f"{stem}_{i}{suffix}"
        if not cand.exists():
            return cand
    return dest_dir / f"{stem}_{int(time.time())}{suffix}"


def browser_headers(url: str, extra: dict = None) -> dict:
    headers = dict(BROWSER_HEADERS)
    base = domain_of(url)
    if base:
        headers["Referer"] = base + "/"
        headers["Sec-Fetch-Site"] = "same-origin"
    if extra:
        headers.update(extra)
    return headers


def polite_pause(request_delay: float):
    time.sleep(max(0.0, float(request_delay)) + random.uniform(0.0, 0.6))


def http_get_with_backoff(url: str, request_delay: float = 1.5, timeout: int = 25, stream: bool = False, retries: int = 3):
    last_exc = None
    for attempt in range(1, retries + 1):
        with NET_SEMAPHORE:
            try:
                resp = requests.get(
                    url,
                    headers=browser_headers(url),
                    timeout=timeout,
                    stream=stream,
                    allow_redirects=True,
                )
                if resp.status_code in (429, 502, 503, 504):
                    retry_after = resp.headers.get("Retry-After", "")
                    try:
                        wait_s = min(60, max(2, int(retry_after)))
                    except (TypeError, ValueError):
                        wait_s = min(60, (2 ** attempt) + random.uniform(0.0, 1.0))
                    logger.warning("HTTP %s for %s (attempt %d/%d). Backoff %ss", resp.status_code, url, attempt, retries, round(wait_s, 1))
                    resp.close()
                    last_exc = RuntimeError(f"HTTP {resp.status_code}")
                    if attempt < retries:
                        time.sleep(wait_s)
                    continue
                resp.raise_for_status()
                polite_pause(request_delay)
                return resp
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                wait_s = min(40, (2 ** attempt) + random.uniform(0.0, 1.0))
                logger.warning("Network error for %s (attempt %d/%d): %s. Backoff %ss", url, attempt, retries, exc, round(wait_s, 1))
                last_exc = exc
                if attempt < retries:
                    time.sleep(wait_s)
            except requests.exceptions.HTTPError as exc:
                code = exc.response.status_code if exc.response is not None else "?"
                logger.warning("HTTP %s blocked/failed for %s: %s", code, url, exc)
                raise
    raise last_exc or RuntimeError(f"Failed to fetch {url}")


def fetch_text(url: str, request_delay: float = 1.5) -> tuple[int, str]:
    resp = http_get_with_backoff(url, request_delay=request_delay, timeout=25, stream=False)
    raw = resp.content[:4_000_000]
    try:
        text = raw.decode(resp.encoding or "utf-8", errors="ignore")
    except LookupError:
        text = raw.decode("utf-8", errors="ignore")
    return resp.status_code, text


def normalize_download_url(url: str) -> str:
    u = (url or "").strip()
    p = urlparse(u)
    host = (p.netloc or "").lower()

    if "drive.google.com" in host:
        m = re.search(r"/file/d/([A-Za-z0-9_-]+)", p.path)
        file_id = m.group(1) if m else ""
        if not file_id:
            qs = dict(parse_qsl(p.query))
            file_id = qs.get("id", "")
        if file_id:
            return f"https://drive.google.com/uc?export=download&id={file_id}"

    if "docs.google.com" in host and "/document/d/" in p.path:
        m = re.search(r"/document/d/([A-Za-z0-9_-]+)", p.path)
        if m:
            return f"https://docs.google.com/document/d/{m.group(1)}/export?format=pdf"

    if "dropbox.com" in host:
        qs = dict(parse_qsl(p.query))
        qs["dl"] = "1"
        return urlunparse(p._replace(query=urlencode(qs)))

    return u


def detect_download_failure_reason(resp, content: bytes) -> str:
    ctype = (resp.headers.get("Content-Type") or "").lower()
    head = (content or b"")[:2048].lower()
    if is_pdf_bytes(content) or "application/pdf" in ctype:
        return ""
    if b"virus scan warning" in head or b"confirm=t" in head or b"download warning" in head:
        return "Google Drive تأكيد تحميل/فحص فيروسات"
    if b"sign in" in head or b"login" in head and b"drive.google" in (resp.url or "").lower():
        return "صفحة تسجيل دخول بدل الملف"
    if "text/html" in ctype:
        return "صفحة HTML بدل ملف PDF (رابط وسيط أو محمية)"
    return f"محتوى غير PDF (Content-Type={ctype or 'غير محدد'})"


def fetch_pdf_bytes(
    url: str,
    request_delay: float = 1.5,
    max_mb: int = 45,
) -> tuple[bytes, str, str]:
    """Verified PDF download into memory (no local file). Returns (data, sha256, error_reason)."""
    normalized = normalize_download_url(url)
    max_bytes = max_mb * 1024 * 1024

    def try_url(target_url: str, confirm: bool = False):
        final_url = target_url
        if confirm:
            sep = "&" if "?" in final_url else "?"
            final_url = f"{final_url}{sep}confirm=t"
        with http_get_with_backoff(final_url, request_delay=request_delay, timeout=60, stream=True) as resp:
            cl = resp.headers.get("content-length")
            if cl:
                try:
                    if int(cl) > max_bytes:
                        return None, "", "", f"حجم الملف يتجاوز حد تيليجرام ({int(cl)/1048576:.1f} MB)"
                except ValueError:
                    pass
            buf = io.BytesIO()
            total = 0
            for chunk in resp.iter_content(chunk_size=1024 * 64):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    return None, "", "", f"الملف تجاوز {max_mb} MB أثناء التحميل"
                buf.write(chunk)
            data = buf.getvalue()
            reason = detect_download_failure_reason(resp, data)
            if reason:
                return None, "", resp.url or final_url, reason
            digest = hashlib.sha256(data).hexdigest()
            return data, digest, resp.url or final_url, ""

    data, digest, _, reason = try_url(normalized)
    if not data and reason and ("تأكيد" in reason or "فحص فيروسات" in reason):
        data, digest, _, reason = try_url(normalized, confirm=True)
    return data, digest, reason


def download_pdf_with_verification(
    url: str,
    dest_dir: Path,
    suggested_name: str,
    request_delay: float = 1.5,
    max_mb: int = 45,
) -> tuple[Path, str, str]:
    """Returns (path, sha256, error_reason). Exactly one of path/error_reason is set."""
    data, digest, reason = fetch_pdf_bytes(url, request_delay=request_delay, max_mb=max_mb)
    if not data:
        return None, "", reason
    path = unique_path(dest_dir, suggested_name)
    path.write_bytes(data)
    return path, digest, ""


def discover_rss_from_html(page_url: str, request_delay: float = 1.5) -> str:
    try:
        _, text = fetch_text(page_url, request_delay=request_delay)
        soup = BeautifulSoup(text, "lxml")
        link = soup.find(
            "link",
            attrs={
                "rel": re.compile("alternate", re.I),
                "type": re.compile(r"(rss|atom)\+xml", re.I),
            },
        )
        if link and link.get("href"):
            return urljoin(page_url, link["href"].strip())
        for a in soup.find_all("a", href=True):
            href = a["href"].lower()
            if any(k in href for k in ("/feed", "rss.xml", "atom.xml", "?feed=")):
                return urljoin(page_url, a["href"].strip())
    except Exception as e:
        logger.warning("discover_rss_from_html failed for %s: %s", page_url, e)
    return ""


def parse_feed_or_sitemap(xml_text: str) -> list[dict]:
    items = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        logger.warning("XML parse error: %s", e)
        return items

    for elem in root.iter():
        tag = elem.tag.split("}")[-1].lower()
        if tag not in ("item", "entry", "url"):
            continue
        title = link = pub_date = ""
        for child in elem:
            ctag = child.tag.split("}")[-1].lower()
            text_val = "".join(child.itertext()).strip()
            if ctag == "title" and text_val:
                title = text_val
            elif ctag == "link":
                link = (child.text or child.attrib.get("href") or "").strip()
            elif ctag == "loc" and text_val:
                link = text_val
            elif ctag in ("pubdate", "published", "updated", "lastmod") and text_val:
                pub_date = text_val
        if link and link.startswith(("http://", "https://")):
            items.append({"title": title or link, "url": link, "date": pub_date[:40]})
    return items


def parse_sitemap_with_index(xml_text: str, base_url: str, request_delay: float = 1.5) -> list[dict]:
    items = parse_feed_or_sitemap(xml_text)
    root = None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return items

    locs = [
        "".join(e.itertext()).strip()
        for e in root.iter()
        if e.tag.split("}")[-1].lower() == "loc"
    ]
    sitemap_locs = [urljoin(base_url, u) for u in locs if u.lower().endswith(".xml") or "sitemap" in u.lower()]
    for child_url in list(dict.fromkeys(sitemap_locs))[:MAX_SITEMAP_CHILDREN]:
        if len(items) >= MAX_SITEMAP_URLS:
            break
        try:
            _, child_xml = fetch_text(child_url, request_delay=request_delay)
            more = parse_feed_or_sitemap(child_xml)
            items.extend(more)
        except Exception as e:
            logger.warning("Sitemap child error (%s): %s", child_url, e)
    seen = set()
    out = []
    for it in items:
        if it["url"] in seen:
            continue
        seen.add(it["url"])
        out.append(it)
    return out[:MAX_SITEMAP_URLS]


def extract_pdf_candidates_from_html(html_text: str, base_url: str, selector: str = "a[href]") -> list[dict]:
    soup = BeautifulSoup(html_text, "lxml")
    results, seen = [], set()

    def add(full: str, label: str):
        if full in seen or not full.startswith(("http://", "https://")):
            return
        if not any(h in full.lower() for h in PDF_HINTS):
            return
        seen.add(full)
        results.append({"title": " ".join((label or "ملف PDF").split()) or "ملف PDF", "url": full})

    for a in soup.select(selector):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        add(urljoin(base_url, href), a.get_text(" ", strip=True))

    # Static JSON catalogues (e.g. books.json) and JS/comment-embedded PDF URLs.
    stripped = (html_text or "").strip()
    if stripped.startswith(("[", "{")):
        try:
            parsed = json.loads(stripped)
            entries = parsed if isinstance(parsed, list) else [parsed]
            for obj in entries:
                if not isinstance(obj, dict):
                    continue
                link = ""
                for key in ("link", "url", "pdf", "file", "href"):
                    if isinstance(obj.get(key), str) and obj[key].strip():
                        link = obj[key].strip()
                        break
                if not link:
                    continue
                title = " | ".join(
                    [safe_text(obj.get(k)) for k in ("grade", "subject", "type", "title") if safe_text(obj.get(k))][:3]
                )
                add(urljoin(base_url, link), title)
        except (ValueError, TypeError):
            pass

    for found in RAW_PDF_URL_RE.findall(html_text or ""):
        add(urljoin(base_url, found.rstrip("\"'")), "ملف PDF")
    return results


def discover_sitemaps(base_url: str, request_delay: float = 1.5) -> str:
    base = domain_of(base_url)
    if not base:
        return ""
    for path in SITEMAP_CANDIDATES:
        candidate = base + path
        try:
            status, text = fetch_text(candidate, request_delay=request_delay)
            if status == 200 and "<" in text and ("<urlset" in text or "<sitemapindex" in text or "<rss" in text or "<feed" in text):
                return candidate
        except Exception:
            continue
    return ""


def collect_stage_a(source: dict, settings: dict) -> tuple[str, list[dict], str]:
    """Stage A: detect effective type and collect items. Returns (effective_type, items, error)."""
    stype = source["type"]
    url = source["url"]
    delay = float(settings.get("request_delay_seconds", 1.5))
    effective = stype
    items = []
    error = ""

    if stype == "auto_discover":
        rss_url = discover_rss_from_html(url, delay)
        if rss_url:
            effective = "rss"
            url = rss_url
        else:
            sm = discover_sitemaps(url, delay)
            if sm:
                effective = "sitemap"
                url = sm
            else:
                effective = "html_pdf"

    try:
        if effective == "rss":
            status, xml_text = fetch_text(url, delay)
            parsed = feedparser.parse(xml_text)
            for entry in parsed.entries:
                link = safe_text(entry.get("link", ""))
                title = safe_text(entry.get("title", "")) or "عنصر جديد"
                pub = safe_text(entry.get("published") or entry.get("updated") or "")[:40]
                if link.startswith(("http://", "https://")):
                    items.append({"title": title, "url": link, "date": pub or datetime.now().strftime("%Y-%m-%d")})
        elif effective == "sitemap":
            status, xml_text = fetch_text(url, delay)
            items = parse_sitemap_with_index(xml_text, url, delay)
        else:
            status, html_text = fetch_text(url, delay)
            items = extract_pdf_candidates_from_html(html_text, url, source.get("link_selector", "a[href]"))
    except requests.exceptions.HTTPError as exc:
        code = exc.response.status_code if exc.response is not None else "?"
        error = f"HTTP {code}"
        logger.warning("Stage A blocked (%s | %s | %s): %s", source["name"], stype, url, error)
    except Exception as exc:
        error = str(exc)[:180]
        logger.warning("Stage A error (%s | %s | %s): %s", source["name"], stype, url, error)

    return effective, items, error


def resolve_stage_b(items: list[dict], source: dict, settings: dict) -> list[dict]:
    """Stage B: depth=1 resolution of article pages into concrete PDF candidates."""
    delay = float(settings.get("request_delay_seconds", 1.5))
    max_articles = int(settings.get("max_article_links_per_source", 15))
    max_depth = int(settings.get("max_depth", 1))
    if max_depth <= 0:
        return items

    pdf_items = [it for it in items if is_pdf_link(it["url"])]
    article_items = [it for it in items if not is_pdf_link(it["url"])][:max_articles]
    resolved = list(pdf_items)

    for art in article_items:
        try:
            _, page_html = fetch_text(art["url"], delay)
            found = extract_pdf_candidates_from_html(page_html, art["url"])
            for f in found:
                resolved.append(
                    {
                        "title": art["title"] if is_pdf_link(f["url"]) else f["title"],
                        "url": f["url"],
                        "date": art.get("date", ""),
                        "via_article": art["url"],
                    }
                )
            if not found:
                logger.info("Stage B: no PDF links in article %s (%s)", art["title"][:60], art["url"])
        except Exception as exc:
            logger.warning("Stage B error for %s: %s", art["url"], exc)

    out, seen = [], set()
    for it in resolved:
        key = normalize_download_url(it["url"])
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out


def tg_api(bot_token: str, method: str, payload: dict = None, files=None, timeout: int = 60):
    url = f"https://api.telegram.org/bot{bot_token}/{method}"
    try:
        if files:
            resp = requests.post(url, data=payload or {}, files=files, timeout=timeout)
        else:
            resp = requests.post(url, json=payload or {}, timeout=timeout)
    except requests.exceptions.RequestException as exc:
        raise RuntimeError(f"Telegram {method} network error: {exc}") from exc
    if resp.status_code != 200:
        raise RuntimeError(f"Telegram {method} error {resp.status_code}: {resp.text[:400]}")
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method} not ok: {str(data)[:400]}")
    return data


def send_message(
    bot_token: str,
    chat_id: str,
    text: str,
    reply_markup=None,
    disable_web_page_preview: bool = True,
):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": disable_web_page_preview,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return tg_api(bot_token, "sendMessage", payload=payload, timeout=35)


def send_document(bot_token: str, chat_id: str, file_path: Path, caption: str):
    mime = mimetypes.guess_type(file_path.name)[0] or "application/pdf"
    with open(file_path, "rb") as f:
        files = {"document": (file_path.name, f, mime)}
        data = {"chat_id": chat_id, "caption": caption[:1000], "parse_mode": "HTML"}
        return tg_api(bot_token, "sendDocument", payload=data, files=files, timeout=180)


def send_document_bytes(bot_token: str, chat_id: str, file_name: str, data: bytes, caption: str):
    """Upload verified PDF bytes directly to a chat/channel without touching local disk."""
    mime = mimetypes.guess_type(file_name)[0] or "application/pdf"
    files = {"document": (file_name, io.BytesIO(data), mime)}
    payload = {"chat_id": chat_id, "caption": caption[:1000], "parse_mode": "HTML"}
    return tg_api(bot_token, "sendDocument", payload=payload, files=files, timeout=180)


def send_document_by_file_id(bot_token: str, chat_id: str, file_id: str, caption: str):
    """Resend an already archived document straight from Telegram by file_id."""
    payload = {
        "chat_id": chat_id,
        "document": file_id,
        "caption": caption[:1000],
        "parse_mode": "HTML",
    }
    return tg_api(bot_token, "sendDocument", payload=payload, timeout=90)


def answer_callback(bot_token: str, callback_query_id: str, text: str = ""):
    return tg_api(
        bot_token,
        "answerCallbackQuery",
        payload={"callback_query_id": callback_query_id, "text": text[:200]},
        timeout=20,
    )


def edit_message_text(bot_token: str, chat_id: str, message_id: int, text: str, reply_markup=None):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return tg_api(bot_token, "editMessageText", payload=payload, timeout=35)


def format_item_html(
    item: dict,
    local_path: Path = None,
    include_link: bool = True,
    fallback_reason: str = "",
    badge: str = "",
    storage_link: str = "",
) -> str:
    title = esc(item.get("title") or "بدون عنوان")
    source = esc(item.get("source") or "غير محدد")
    category = esc(item.get("category") or "عام")
    date = esc(item.get("date") or item.get("seen_at", "")[:10] or "—")
    tag = "PDF" if is_pdf_link(item.get("url", "")) else "رابط"
    lines = [
        f"<b>📄 {title}</b>",
        f"🗂️ المصدر: <b>{source}</b>",
        f"🏷️ التصنيف: <b>{category}</b> | النوع: {tag}" + (f" | الحفظ: {badge}" if badge else ""),
        f"🕒 التاريخ: {date}",
    ]
    if include_link and item.get("url"):
        lines.append(f'<a href="{esc(item["url"])}">🔗 فتح الرابط</a>')
    if storage_link:
        lines.append(f'<a href="{esc(storage_link)}">☁️ نسخة قناة التخزين</a>')
    if local_path:
        lines.append(f"💾 الملف: <code>{esc(local_path.name)}</code>")
    if fallback_reason:
        lines.append(f"⚠️ سبب إرسال الرابط بدل الملف: {esc(fallback_reason)}")
    return "\n".join(lines)


def format_storage_notification_html(item: dict, entry: dict, fallback_reason: str = "") -> str:
    """Compact HTML notice in the control chat instead of uploading the same PDF twice."""
    lines = [
        f"<b>📄 {esc(item.get('title') or 'بدون عنوان')}</b>",
        "☁️ <b>محفوظ في قناة التخزين</b> (بدون رفع مكرر)",
        f"🗂️ المصدر: <b>{esc(item.get('source') or 'غير محدد')}</b>",
        f"🏷️ التصنيف: <b>{esc(item.get('category') or 'عام')}</b>",
    ]
    link = entry.get("storage_link") or ""
    if link:
        lines.append(f'<a href="{esc(link)}">🔗 فتح الملف في قناة التخزين</a>')
    if fallback_reason:
        lines.append(f"ℹ️ {esc(fallback_reason)}")
    return "\n".join(lines)


def format_archive_page(items, mode: str, page: int, total_pages: int, total_items: int, badge_fn=None) -> str:
    heading = "📚 الأرشيف الكامل (القديم والجديد)" if mode == "all" else "🆕 الجديد فقط"
    lines = [f"<b>{heading}</b>", f"الصفحة {page + 1} من {max(1, total_pages)} — إجمالي العناصر: {total_items}", ""]
    if not items:
        lines.append("لا توجد عناصر في هذا القسم حالياً.")
        return "\n".join(lines)
    for item in items:
        badge = badge_fn(item) if badge_fn else ""
        storage_link = item.get("storage_link") or ""
        lines.append(format_item_html(item, include_link=True, badge=badge, storage_link=storage_link))
        lines.append("")
    return "\n".join(lines).strip()


def archive_keyboard(mode: str, page: int, total_pages: int) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "⬅️ السابق", "callback_data": f"arch:{mode}:{max(0, page - 1)}"},
                {"text": f"{page + 1}/{max(1, total_pages)}", "callback_data": "arch:noop"},
                {"text": "التالي ➡️", "callback_data": f"arch:{mode}:{min(max(0, total_pages - 1), page + 1)}"},
            ],
            [
                {"text": "🆕 الجديد فقط", "callback_data": "arch:new:0"},
                {"text": "📚 الكل", "callback_data": "arch:all:0"},
            ],
        ]
    }


def files_keyboard(count: int, page: int, total_pages: int) -> dict:
    row_counts = [
        {"text": f"{'✅ ' if c == count else ''}{c} ملفات", "callback_data": f"files:count:{c}"}
        for c in FILE_COUNT_OPTIONS
    ]
    return {
        "inline_keyboard": [
            [
                {"text": "⬅️ السابق", "callback_data": f"files:page:{max(0, page - 1)}:{count}"},
                {"text": f"{page + 1}/{max(1, total_pages)}", "callback_data": "files:noop"},
                {"text": "التالي ➡️", "callback_data": f"files:page:{min(max(0, total_pages - 1), page + 1)}:{count}"},
            ],
            row_counts,
        ]
    }


def sources_html(sources, stats):
    grouped = {}
    for s in sources:
        grouped.setdefault(s.get("category") or "عام", []).append(s)
    lines = ["<b>🗂️ المصادر مجمّعة حسب التصنيف</b>", ""]
    if not grouped:
        lines.append("لا توجد مصادر مضافة في sources.json")
        return "\n".join(lines)
    for category in sorted(grouped.keys(), key=lambda x: x.lower()):
        lines.append(f"▸ <b>{esc(category)}</b>")
        for i, s in enumerate(grouped[category], 1):
            state = "✅ مفعّل" if s.get("enabled") else "⛔ معطّل"
            st = stats.get(s["name"], {})
            last = ""
            if st:
                last = (
                    f" | آخر فحص: {esc(st.get('effective_type', s['type']))} "
                    f"HTTP {esc(st.get('status', '—'))} • عناصر {st.get('items_found', 0)} "
                    f"• PDF {st.get('pdfs_downloaded', 0)} • روابط بديلة {st.get('fallbacks_sent', 0)}"
                )
            lines.append(
                f"  {i}. <b>{esc(s.get('name'))}</b> [{esc(s['type'])}] — {state}{last}\n"
                f'     <a href="{esc(s.get("url"))}">{esc(s.get("url"))[:70]}</a>'
            )
        lines.append("")
    return "\n".join(lines).strip()


class Bot:
    def __init__(self):
        load_env_file(ENV_PATH)
        self.bot_token = env("BOT_TOKEN")
        self.chat_id = env("CHAT_ID", DEFAULT_CHAT_ID) or DEFAULT_CHAT_ID
        self.storage_chat_id = env("STORAGE_CHAT_ID", DEFAULT_STORAGE_CHAT_ID) or DEFAULT_STORAGE_CHAT_ID
        mirror_raw = env("STORAGE_MIRROR", "true").lower()
        self.storage_mirror = mirror_raw not in ("0", "false", "no", "off", "none", "")
        self.storage_ok = False
        self.poll_seconds = int(env("POLL_SECONDS", "300") or "300")
        self.request_delay = float(env("REQUEST_DELAY", "2") or "2")
        self.user_agent = env("USER_AGENT", "")
        if self.user_agent:
            BROWSER_HEADERS["User-Agent"] = self.user_agent

        if not self.bot_token or not self.chat_id:
            raise SystemExit("BOT_TOKEN أو CHAT_ID غير مضبوط. راجع ملف .env")

        self.lock = threading.Lock()
        self.seen = load_seen()
        self.seen_ids = set(self.seen.get("ids", []))
        self.latest = load_latest()
        self.hashes = load_hashes()
        self.source_stats = load_source_stats()
        self.storage_index = load_storage_index()
        self.state = load_state()
        self.stop_event = threading.Event()

    def save_all(self):
        with self.lock:
            self.seen["ids"] = list(self.seen_ids)[-5000:]
            save_seen(self.seen)
            self.latest["items"] = self.latest.get("items", [])[:500]
            save_latest(self.latest)
            save_hashes(self.hashes)
            save_source_stats(self.source_stats)
            with STORAGE_LOCK:
                save_storage_index(self.storage_index)
            save_state(self.state)

    # -------------------- Storage index helpers --------------------

    def item_keys(self, item: dict) -> tuple[str, str]:
        url = safe_text(item.get("url") or "")
        normalized = normalize_download_url(url)
        key = make_id(safe_text(item.get("effective_type") or "rss"), normalized) if url else ""
        return key, normalized

    def find_storage_entry(self, digest: str = "", item: dict = None) -> dict:
        with STORAGE_LOCK:
            if digest:
                found = self.storage_index["by_sha256"].get(digest)
                if isinstance(found, dict) and found.get("file_id"):
                    return dict(found)
            if item:
                key, normalized = self.item_keys(item)
                for candidate in (
                    self.storage_index["by_sha256"].get(safe_text(item.get("sha256"))),
                    self.storage_index["by_key"].get(key) if key else None,
                    self.storage_index["by_url"].get(normalized) if normalized else None,
                    self.storage_index["by_url"].get(safe_text(item.get("url"))) if item.get("url") else None,
                ):
                    if isinstance(candidate, dict) and candidate.get("file_id"):
                        return dict(candidate)
        return {}

    def index_storage_entry(self, entry: dict):
        digest = safe_text(entry.get("sha256"))
        key = safe_text(entry.get("key"))
        normalized = safe_text(entry.get("normalized_url"))
        with STORAGE_LOCK:
            if digest:
                self.storage_index["by_sha256"][digest] = entry
            if key:
                self.storage_index["by_key"][key] = entry
            if normalized:
                self.storage_index["by_url"][normalized] = entry
            save_storage_index(self.storage_index)

    def build_storage_entry(self, resp: dict, *, digest: str, file_name: str, item: dict, local_path: Path = None):
        result = resp.get("result") or {}
        doc = result.get("document") or {}
        file_id = safe_text(doc.get("file_id"))
        unique_id = safe_text(doc.get("file_unique_id"))
        message_id = result.get("message_id")
        if not file_id:
            logger.warning("STORAGE_INDEX skipped: sendDocument returned no file_id (message_id=%s)", message_id)
            return {}
        key, normalized = self.item_keys(item)
        entry = {
            "sha256": digest,
            "file_id": file_id,
            "unique_id": unique_id,
            "file_unique_id": unique_id,
            "message_id": message_id,
            "storage_chat_id": str(self.storage_chat_id),
            "storage_link": make_storage_link(self.storage_chat_id, message_id),
            "file_name": file_name,
            "source": safe_text(item.get("source") or ""),
            "category": safe_text(item.get("category") or "عام"),
            "title": safe_text(item.get("title") or ""),
            "url": safe_text(item.get("url") or ""),
            "key": key,
            "normalized_url": normalized,
            "local_path": str(local_path) if local_path else "",
            "saved_at": datetime.now().isoformat(timespec="seconds"),
        }
        self.index_storage_entry(entry)
        logger.info(
            "STORAGE_SAVED sha256=%s file_id=%s unique_id=%s message_id=%s link=%s",
            digest[:12], file_id[:24], unique_id[:16], message_id, entry["storage_link"] or "-",
        )
        return entry

    def upload_pdf_bytes_to_storage(self, data: bytes, file_name: str, digest: str, item: dict) -> dict:
        if not (self.storage_mirror and self.storage_chat_id):
            return {}
        cached = self.find_storage_entry(digest=digest, item=item)
        if cached:
            logger.info("STORAGE_CACHE_HIT sha256=%s file_id=%s (no re-upload)", digest[:12], cached["file_id"][:24])
            return cached
        caption = format_item_html(item, include_link=True)
        try:
            resp = send_document_bytes(self.bot_token, self.storage_chat_id, file_name, data, caption)
            return self.build_storage_entry(resp, digest=digest, file_name=file_name, item=item)
        except Exception as e:
            log_tg_error("sendDocument(bytes) -> STORAGE_CHAT_ID", e)
            return {}

    def upload_local_to_storage(self, item: dict, local_path: Path, digest: str = "") -> dict:
        if not (self.storage_mirror and self.storage_chat_id) or not local_path or not local_path.is_file():
            return {}
        digest = digest or sha256_of_file(local_path)
        cached = self.find_storage_entry(digest=digest, item=item)
        if cached:
            return cached
        caption = format_item_html(item, include_link=True)
        try:
            resp = send_document(self.bot_token, self.storage_chat_id, local_path, caption)
            return self.build_storage_entry(resp, digest=digest, file_name=local_path.name, item=item, local_path=local_path)
        except Exception as e:
            log_tg_error("sendDocument(local) -> STORAGE_CHAT_ID", e)
            return {}

    def resolve_local_path(self, entry: dict = None, item: dict = None, digest: str = "") -> Path:
        with self.lock:
            hashes = dict(self.hashes.get("hashes", {}))
        candidates = []
        if entry:
            if entry.get("local_path"):
                candidates.append(Path(entry["local_path"]))
            if entry.get("file_name"):
                candidates.append(DOWNLOADS_DIR / entry["file_name"])
        if item and item.get("local_path"):
            candidates.append(Path(item["local_path"]))
        d = digest or (item.get("sha256") if item else "") or (entry.get("sha256") if entry else "")
        if d and isinstance(hashes.get(d), str):
            hval = hashes[d]
            if hval and not hval.startswith(("http://", "https://")):
                candidates.append(Path(hval))
        for c in candidates:
            try:
                if c.is_file():
                    return c
            except OSError:
                continue
        return None

    def check_storage_access(self):
        """Lightweight startup permission check; never stops the bot on failure."""
        if not self.storage_mirror:
            logger.info("STORAGE_CHECK disabled (STORAGE_MIRROR=false).")
            self.storage_ok = False
            return False
        try:
            me = tg_api(self.bot_token, "getMe", payload={}, timeout=20).get("result", {})
            bot_id = me.get("id")
            chat = tg_api(
                self.bot_token, "getChat", payload={"chat_id": self.storage_chat_id}, timeout=20
            ).get("result", {})
            logger.info(
                "STORAGE_CHECK chat_id=%s type=%s title=%s",
                self.storage_chat_id,
                chat.get("type", "?"),
                safe_text(chat.get("title") or chat.get("username") or "—"),
            )
            if bot_id:
                member = tg_api(
                    self.bot_token,
                    "getChatMember",
                    payload={"chat_id": self.storage_chat_id, "user_id": bot_id},
                    timeout=20,
                ).get("result", {})
                status = safe_text(member.get("status"))
                can_post = status == "creator" or (
                    status == "administrator" and bool(member.get("can_post_messages"))
                )
                if can_post:
                    self.storage_ok = True
                    logger.info("STORAGE_CHECK OK: البوت أدمن بصلاحية النشر في القناة %s.", self.storage_chat_id)
                else:
                    self.storage_ok = False
                    logger.warning(
                        "STORAGE_CHECK WARNING: البوت ليس أدمن بصلاحية نشر الملفات في القناة %s "
                        "(status=%s, can_post_messages=%s) — رفع الملفات سيفشل حتى تمنحه الصلاحية، والبوت سيستمر بالعمل.",
                        self.storage_chat_id, status, member.get("can_post_messages"),
                    )
            else:
                self.storage_ok = True
            return self.storage_ok
        except Exception as e:
            self.storage_ok = False
            kind = log_tg_error("STORAGE_CHECK getChat/getChatMember", e)
            logger.warning(
                "STORAGE_CHECK failed (kind=%s) for chat_id=%s; البوت يعمل بدون أرشيف قناة مؤقتاً.",
                kind, self.storage_chat_id,
            )
            return False

    # -------------------- Core state / delivery --------------------

    def remember_item(
        self,
        item,
        local_path: Path = None,
        is_new: bool = True,
        fallback_reason: str = "",
        digest: str = "",
        storage_entry: dict = None,
    ):
        items = self.latest.get("items", [])
        url = item.get("url", "")
        items = [x for x in items if x.get("url") != url]
        entry = {
            "source": item.get("source", ""),
            "category": item.get("category", "عام"),
            "title": item.get("title", ""),
            "url": url,
            "date": item.get("date", ""),
            "local_path": str(local_path) if local_path else "",
            "sha256": digest,
            "file_id": safe_text((storage_entry or {}).get("file_id")),
            "message_id": (storage_entry or {}).get("message_id"),
            "storage_link": safe_text((storage_entry or {}).get("storage_link")),
            "storage_chat_id": safe_text((storage_entry or {}).get("storage_chat_id")),
            "fallback_reason": fallback_reason,
            "is_new": bool(is_new),
            "seen_at": datetime.now().isoformat(timespec="seconds"),
        }
        items.insert(0, entry)
        self.latest["items"] = items[:500]

    def send_item(self, chat_id: str, item: dict, local_path: Path = None, fallback_reason: str = "", storage_entry: dict = None):
        """Deliver a new item: archive to channel first, then compact notice in control chat."""
        digest = item.get("sha256") or (sha256_of_file(local_path) if local_path and local_path.is_file() else "")
        entry = storage_entry or self.find_storage_entry(digest=digest, item=item)

        if not entry and self.storage_mirror and self.storage_chat_id and local_path and local_path.is_file():
            entry = self.upload_local_to_storage(item, local_path, digest)

        if entry and entry.get("file_id"):
            if str(chat_id) == str(self.chat_id):
                try:
                    send_message(
                        self.bot_token,
                        chat_id,
                        format_storage_notification_html(item, entry, fallback_reason=fallback_reason),
                        reply_markup=MAIN_KEYBOARD,
                        disable_web_page_preview=False,
                    )
                    logger.info(
                        "STORAGE_NOTICE chat_id=%s file_id=%s message_id=%s (no duplicate upload)",
                        chat_id, entry["file_id"][:24], entry.get("message_id"),
                    )
                    return "storage_notice"
                except Exception as e:
                    log_tg_error("sendMessage(storage notice)", e)
            else:
                caption = format_item_html(
                    item,
                    local_path=None,
                    fallback_reason=fallback_reason,
                    badge="☁️ قناة",
                    storage_link=entry.get("storage_link", ""),
                )
                try:
                    send_document_by_file_id(self.bot_token, chat_id, entry["file_id"], caption)
                    return "file_id"
                except Exception as e:
                    kind = log_tg_error("sendDocument(file_id) in send_item", e)
                    fallback_reason = (fallback_reason + " | " if fallback_reason else "") + f"فشل الإرسال من القناة ({kind})"

        caption = format_item_html(item, local_path=local_path, fallback_reason=fallback_reason)
        if local_path and local_path.exists() and local_path.is_file():
            try:
                send_document(self.bot_token, chat_id, local_path, caption)
                return "document"
            except Exception as e:
                log_tg_error("sendDocument(local) in send_item", e)
                fallback_reason = (fallback_reason + " | " if fallback_reason else "") + "فشل إرسال الملف في تيليجرام"
                caption = format_item_html(item, local_path=None, fallback_reason=fallback_reason)
        send_message(self.bot_token, chat_id, caption, reply_markup=MAIN_KEYBOARD, disable_web_page_preview=False)
        return "message"

    def deliver_stored_file(self, chat_id: str, item: dict, row: dict) -> str:
        """`📄 آخر الملفات`: send by file_id first, then local disk fallback + reindex."""
        caption = format_item_html(
            item,
            local_path=None,
            fallback_reason=item.get("fallback_reason", ""),
            badge="☁️ قناة" if row.get("file_id") else "💾 محلي",
            storage_link=row.get("storage_link", ""),
        )
        file_id = safe_text(row.get("file_id"))
        if file_id:
            try:
                send_document_by_file_id(self.bot_token, chat_id, file_id, caption)
                logger.info(
                    "FILE_FROM_STORAGE file_id=%s message_id=%s sha256=%s",
                    file_id[:24], row.get("message_id"), str(row.get("digest") or "")[:12],
                )
                return "file_id"
            except Exception as e:
                kind = log_tg_error("sendDocument(file_id) in آخر الملفات", e)
                caption = format_item_html(
                    item,
                    local_path=None,
                    fallback_reason=f"تعذر الإرسال بـ file_id ({kind})، جاري الرفع من القرص",
                    badge="💾 محلي",
                )

        local_path = row.get("local_path") or self.resolve_local_path(row, item, row.get("digest", ""))
        if local_path and local_path.is_file():
            try:
                send_document(self.bot_token, chat_id, local_path, caption)
                logger.info("FILE_LOCAL_FALLBACK path=%s", local_path.name)
                digest = safe_text(row.get("digest")) or sha256_of_file(local_path)
                new_entry = self.upload_local_to_storage(item, local_path, digest)
                if new_entry:
                    logger.info(
                        "STORAGE_REINDEX file_id=%s message_id=%s sha256=%s",
                        new_entry["file_id"][:24], new_entry.get("message_id"), digest[:12],
                    )
                return "document"
            except Exception as e:
                log_tg_error("sendDocument(local) in آخر الملفات", e)

        reason = "الملف غير متاح لا في قناة التخزين ولا على القرص المحلي"
        send_message(
            self.bot_token,
            chat_id,
            format_item_html(item, fallback_reason=reason, badge="🔗 رابط"),
            reply_markup=MAIN_KEYBOARD,
            disable_web_page_preview=False,
        )
        return "message"

    def process_one_source(self, source: dict, settings: dict):
        """Stages A -> B -> C for a single source, fully isolated."""
        sname = source["name"]
        delay = float(settings.get("request_delay_seconds", 1.5))
        max_mb = int(settings.get("max_pdf_mb", 45))
        max_new = max(1, int(settings.get("max_new_items_per_source", 10)))
        new_processed = 0
        stats = {
            "effective_type": source["type"],
            "status": "OK",
            "items_found": 0,
            "pdfs_downloaded": 0,
            "fallbacks_sent": 0,
            "last_error": "",
            "checked_at": datetime.now().isoformat(timespec="seconds"),
        }
        discovered = []
        use_storage = bool(self.storage_mirror and self.storage_chat_id)

        try:
            effective, stage_a_items, stage_a_error = collect_stage_a(source, settings)
            stats["effective_type"] = effective
            stats["items_found"] = len(stage_a_items)
            if stage_a_error:
                stats["status"] = stage_a_error
                stats["last_error"] = stage_a_error

            stage_b_items = resolve_stage_b(stage_a_items, source, settings) if not stage_a_error else []

            for cand in stage_b_items:
                candidate_url = cand["url"]
                item = {
                    "source": sname,
                    "category": source.get("category", "عام"),
                    "title": cand.get("title") or "ملف PDF",
                    "url": candidate_url,
                    "date": cand.get("date") or datetime.now().strftime("%Y-%m-%d"),
                    "effective_type": effective,
                }
                url_id = make_id(effective, normalize_download_url(candidate_url))
                with self.lock:
                    if url_id in self.seen_ids:
                        continue

                suggested = build_pdf_filename(item["category"], sname, item["title"])
                digest = ""
                local_path = None
                pdf_bytes = None
                storage_entry = {}

                if use_storage:
                    pdf_bytes, digest, download_error = fetch_pdf_bytes(
                        candidate_url, request_delay=delay, max_mb=max_mb
                    )
                else:
                    local_path, digest, download_error = download_pdf_with_verification(
                        candidate_url, DOWNLOADS_DIR, suggested, request_delay=delay, max_mb=max_mb
                    )

                if digest:
                    with self.lock:
                        existing = self.hashes["hashes"].get(digest)
                        storage_entry = self.find_storage_entry(digest=digest, item=item)
                        local_exists = bool(existing and not str(existing).startswith(("http://", "https://")) and Path(existing).is_file())
                        duplicate = bool(
                            (existing and (local_exists or str(existing).startswith("https://t.me/c/")))
                            or storage_entry.get("file_id")
                        )
                        if duplicate:
                            download_error = "نسخة مكررة بنفس المحتوى (sha256)"
                            stats["fallbacks_sent"] += 1
                            if not storage_entry and pdf_bytes is not None:
                                # Same content under a new URL: index it in the channel without re-uploading to disk.
                                storage_entry = self.upload_pdf_bytes_to_storage(
                                    pdf_bytes, suggested, digest, item
                                )
                        else:
                            stats["pdfs_downloaded"] += 1
                            if pdf_bytes is not None:
                                storage_entry = self.upload_pdf_bytes_to_storage(
                                    pdf_bytes, suggested, digest, item
                                )
                                self.hashes["hashes"][digest] = storage_entry.get("storage_link") or ""
                            else:
                                self.hashes["hashes"][digest] = str(local_path)
                                storage_entry = self.upload_local_to_storage(item, local_path, digest)
                elif download_error:
                    stats["fallbacks_sent"] += 1
                    logger.warning(
                        "Fallback for %s | %s | %s | reason=%s",
                        sname, item["title"][:60], candidate_url, download_error,
                    )

                with self.lock:
                    if url_id in self.seen_ids:
                        continue
                    self.seen_ids.add(url_id)
                    valid_local = (
                        local_path
                        if (digest and local_path and local_path.is_file() and not download_error.startswith("نسخة مكررة"))
                        else None
                    )
                    self.remember_item(
                        item,
                        local_path=valid_local,
                        is_new=True,
                        fallback_reason=download_error,
                        digest=digest,
                        storage_entry=storage_entry,
                    )
                    discovered.append(
                        {
                            "item": item,
                            "local_path": valid_local,
                            "fallback_reason": download_error,
                            "digest": digest,
                            "storage_entry": storage_entry,
                        }
                    )
                    new_processed += 1
                    if new_processed >= max_new:
                        logger.info("Source cap reached (%s): %d new items processed this cycle", sname, new_processed)
                        break
        except Exception as exc:
            stats["status"] = "ERROR"
            stats["last_error"] = str(exc)[:200]
            logger.exception("Source isolated failure (%s): %s", sname, exc)
        finally:
            logger.info(
                "SOURCE_DIAG source_name=%s effective_type=%s status=%s items_found=%d pdfs_downloaded=%d fallbacks_sent=%d error=%s",
                sname,
                stats["effective_type"],
                stats["status"],
                stats["items_found"],
                stats["pdfs_downloaded"],
                stats["fallbacks_sent"],
                stats["last_error"] or "-",
            )
            with self.lock:
                self.source_stats["sources"][sname] = stats

        return {"source": sname, "stats": stats, "discovered": discovered}

    def scan_sources(self, send_new=False, notify_chat=None):
        sources, settings = load_sources_and_settings()
        max_workers = min(3, max(1, len(sources)))
        all_discovered = []
        total_found = 0

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(self.process_one_source, s, settings): s
                for s in sources
                if s.get("enabled", True)
            }
            for s in sources:
                if not s.get("enabled", True):
                    logger.info(
                        "SOURCE_DIAG source_name=%s effective_type=%s status=DISABLED items_found=0 pdfs_downloaded=0 fallbacks_sent=0 error=-",
                        s["name"],
                        s["type"],
                    )
            for fut in concurrent.futures.as_completed(futures):
                try:
                    result = fut.result()
                    all_discovered.extend(result["discovered"])
                    total_found += result["stats"]["items_found"]
                except Exception as exc:
                    logger.exception("Worker crash: %s", exc)

        all_discovered.sort(key=lambda d: d["item"].get("seen_at", ""), reverse=True)
        if send_new and notify_chat:
            for d in all_discovered:
                try:
                    self.send_item(
                        notify_chat,
                        d["item"],
                        local_path=d["local_path"],
                        fallback_reason=d["fallback_reason"],
                        storage_entry=d.get("storage_entry"),
                    )
                    time.sleep(max(0.4, float(settings.get("request_delay_seconds", 1.5)) / 2))
                except Exception as e:
                    logger.exception("Send new item failed: %s", e)

        self.save_all()
        return {"found": total_found, "new": len(all_discovered), "new_items": [d["item"] for d in all_discovered]}

    def show_welcome(self, chat_id: str):
        text = (
            "<b>👋 أهلاً بك في بوت الثانوية العامة</b>\n\n"
            "البوت يعمل <b>بالأزرار فقط</b>، ويرسل لك الملفات الجديدة تلقائياً.\n"
            "الملفات تُحفظ في قناة التخزين الدائمة ويُعاد إرسالها من القناة مباشرة.\n"
            "اختر من اللوحة أسفل الشاشة:"
        )
        send_message(self.bot_token, chat_id, text, reply_markup=MAIN_KEYBOARD)

    def handle_buttons(self, chat_id: str, text: str):
        if str(chat_id) != str(self.chat_id):
            logger.info("Ignored message from unauthorized chat_id=%s", chat_id)
            return
        raw = safe_text(text)
        if raw.startswith("/") or raw not in ALL_BUTTONS:
            send_message(
                self.bot_token,
                chat_id,
                "⚠️ البوت يعمل <b>بالأزرار فقط</b>، أوامر السلاش متوقفة. استخدم اللوحة أسفل الشاشة.",
                reply_markup=MAIN_KEYBOARD,
            )
            return

        logger.info("Button pressed by %s: %s", chat_id, raw)

        if raw == BTN_CHECK:
            send_message(self.bot_token, chat_id, "🔍 جاري فحص المصادر... (الجديد فقط)", reply_markup=MAIN_KEYBOARD)
            result = self.scan_sources(send_new=True, notify_chat=chat_id)
            if result["new"] == 0:
                send_message(
                    self.bot_token,
                    chat_id,
                    f"✅ تم الفحص. لا يوجد جديد حالياً.\n(تمت قراءة {result['found']} عنصر من المصادر المفعّلة)",
                    reply_markup=MAIN_KEYBOARD,
                )
            else:
                send_message(self.bot_token, chat_id, f"✅ تم إرسال {result['new']} عنصر جديد.", reply_markup=MAIN_KEYBOARD)
            return

        if raw == BTN_ARCHIVE:
            self.send_archive_page(chat_id, mode=self.state.get("archive_mode", "all"), page=0, edit=None)
            return

        if raw == BTN_FILES:
            self.send_files_page(chat_id, count=int(self.state.get("files_count", 5) or 5), page=0, edit=None)
            return

        if raw == BTN_SOURCES:
            sources, _ = load_sources_and_settings()
            with self.lock:
                stats = dict(self.source_stats.get("sources", {}))
            send_message(self.bot_token, chat_id, sources_html(sources, stats), reply_markup=MAIN_KEYBOARD)
            return

        if raw == BTN_STATUS:
            sources, _ = load_sources_and_settings()
            with self.lock:
                latest_count = len(self.latest.get("items", []))
                seen_count = len(self.seen_ids)
                files_count = len(list(DOWNLOADS_DIR.glob("*.pdf")))
                hashes_count = len(self.hashes.get("hashes", {}))
                with STORAGE_LOCK:
                    storage_count = sum(
                        1 for e in self.storage_index["by_sha256"].values() if e.get("file_id")
                    )
            active = sum(1 for s in sources if s.get("enabled", True))
            disabled = sum(1 for s in sources if not s.get("enabled", True))
            storage_state = (
                f"✅ متصل ({self.storage_chat_id})" if self.storage_ok
                else ("⚠️ تحذير صلاحيات/اتصال" if self.storage_mirror else "⛔ معطّل")
            )
            text = (
                "<b>📊 حالة البوت</b>\n\n"
                "الحالة: ✅ شغال\n"
                f"⏱️ الفحص التلقائي كل: {self.poll_seconds} ثانية\n"
                f"🗂️ المصادر: {active} مفعّل / {disabled} معطّل\n"
                f"📦 العناصر المحفوظة: {latest_count}\n"
                f"☁️ قناة التخزين: {storage_state} — ملفات مؤرشفة: {storage_count}\n"
                f"📄 ملفات PDF محلية: {files_count}\n"
                f"🔐 بصمات SHA256 فريدة: {hashes_count}\n"
                f"🔖 معروف سابقاً (منع التكرار): {seen_count}"
            )
            send_message(self.bot_token, chat_id, text, reply_markup=MAIN_KEYBOARD)
            return

        if raw == BTN_STORAGE:
            if self.storage_mirror and not self.storage_ok:
                self.check_storage_access()
            with STORAGE_LOCK:
                by_sha = self.storage_index.get("by_sha256", {})
                indexed = len(by_sha)
                with_file_id = sum(1 for e in by_sha.values() if isinstance(e, dict) and e.get("file_id"))
                key_aliases = len(self.storage_index.get("by_key", {}))
                url_aliases = len(self.storage_index.get("by_url", {}))
            if not self.storage_mirror:
                state = "⛔ معطّل (STORAGE_MIRROR=false)"
            elif self.storage_ok:
                state = "✅ متصل وله صلاحية النشر"
            else:
                state = "⚠️ تعذّر تأكيد الصلاحية — راجع data/bot.log"
            cid = str(self.storage_chat_id)
            if cid.startswith("-100"):
                cid = cid[4:]
            channel_link = f"https://t.me/c/{cid}"
            text = (
                "<b>☁️ قناة التخزين الدائمة</b>\n\n"
                f"🆔 القناة: <code>{esc(self.storage_chat_id)}</code>\n"
                f'🔗 <a href="{esc(channel_link)}">فتح القناة</a>\n'
                f"الحالة: {state}\n"
                f"📦 العناصر في <code>data/storage_index.json</code>: <b>{indexed}</b>\n"
                f"   • بـ file_id صالح: {with_file_id}\n"
                f"   • مفاتيح / روابط مفهرسة: {key_aliases} / {url_aliases}\n\n"
                "الملفات تُحفظ في القناة ويُعاد إرسالها منها مباشرة."
            )
            send_message(self.bot_token, chat_id, text, reply_markup=MAIN_KEYBOARD)
            return

    def archive_items(self, mode: str):
        with self.lock:
            items = list(self.latest.get("items", []))
        if mode == "new":
            items = [it for it in items if it.get("is_new")]
        return items

    def storage_badge(self, item: dict) -> str:
        if item.get("file_id") or self.find_storage_entry(digest=safe_text(item.get("sha256")), item=item).get("file_id"):
            return "☁️ قناة"
        local = self.resolve_local_path(item=item, digest=safe_text(item.get("sha256")))
        if local:
            return "💾 محلي"
        return "🔗 رابط"

    def send_archive_page(self, chat_id: str, mode: str, page: int, edit=None):
        mode = "new" if mode == "new" else "all"
        items = self.archive_items(mode)
        total_pages = max(1, (len(items) + ARCHIVE_PER_PAGE - 1) // ARCHIVE_PER_PAGE)
        page = max(0, min(page, total_pages - 1))
        slice_items = items[page * ARCHIVE_PER_PAGE : (page + 1) * ARCHIVE_PER_PAGE]

        self.state["archive_mode"] = mode
        self.state["archive_page"] = page
        save_state(self.state)

        text = format_archive_page(
            slice_items, mode, page, total_pages, len(items), badge_fn=self.storage_badge
        )
        markup = archive_keyboard(mode, page, total_pages)
        try:
            if edit:
                edit_message_text(self.bot_token, edit[0], edit[1], text, reply_markup=markup)
            else:
                send_message(self.bot_token, chat_id, text, reply_markup=markup)
        except RuntimeError as e:
            kind = log_tg_error("send_archive_page", e)
            if kind == "MESSAGE_NOT_MODIFIED":
                return
            send_message(self.bot_token, chat_id, text, reply_markup=markup)

    def archive_file_rows(self):
        """Channel archive entries first, plus any remaining local PDFs in data/downloads/."""
        with self.lock:
            hashes = dict(self.hashes.get("hashes", {}))
            latest = list(self.latest.get("items", []))
        with STORAGE_LOCK:
            entries = list(self.storage_index["by_sha256"].items())
        latest_by_url = {it.get("url"): it for it in latest if it.get("url")}
        rows = []
        covered_names = set()
        for digest, entry in entries:
            if not isinstance(entry, dict):
                continue
            file_name = safe_text(entry.get("file_name"))
            if file_name:
                covered_names.add(file_name)
            item = latest_by_url.get(entry.get("url"), {})
            rows.append(
                {
                    "digest": digest,
                    "file_id": safe_text(entry.get("file_id")),
                    "message_id": entry.get("message_id"),
                    "storage_link": safe_text(entry.get("storage_link")),
                    "file_name": file_name,
                    "local_path": self.resolve_local_path(entry=entry, digest=digest),
                    "saved_at": safe_text(entry.get("saved_at")),
                    "source": safe_text(entry.get("source") or item.get("source")),
                    "category": safe_text(entry.get("category") or item.get("category")),
                    "title": safe_text(entry.get("title") or item.get("title") or file_name),
                    "url": safe_text(entry.get("url")),
                    "fallback_reason": safe_text(item.get("fallback_reason")),
                }
            )
        for p in DOWNLOADS_DIR.glob("*.pdf"):
            if not p.is_file() or p.name in covered_names:
                continue
            digest = sha256_of_file(p)
            item = latest_by_url.get(hashes.get(digest), {})
            rows.append(
                {
                    "digest": digest,
                    "file_id": "",
                    "message_id": None,
                    "storage_link": "",
                    "file_name": p.name,
                    "local_path": p,
                    "saved_at": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds"),
                    "source": safe_text(item.get("source") or "ملف محمّل"),
                    "category": safe_text(item.get("category") or "أرشيف"),
                    "title": safe_text(item.get("title") or p.stem),
                    "url": safe_text(item.get("url") or hashes.get(digest) or ""),
                    "fallback_reason": safe_text(item.get("fallback_reason")),
                }
            )
        rows.sort(key=lambda r: r.get("saved_at") or "", reverse=True)
        return rows

    def send_files_page(self, chat_id: str, count: int, page: int, edit=None):
        count = int(count) if int(count) in FILE_COUNT_OPTIONS else 5
        rows = self.archive_file_rows()
        total_pages = max(1, (len(rows) + count - 1) // count)
        page = max(0, min(page, total_pages - 1))
        slice_rows = rows[page * count : (page + 1) * count]

        self.state["files_count"] = count
        self.state["files_page"] = page
        save_state(self.state)

        cloud_count = sum(1 for r in rows if r.get("file_id"))
        local_count = sum(1 for r in rows if not r.get("file_id") and r.get("local_path"))
        lines = [
            "<b>📄 آخر ملفات PDF</b>",
            f"الصفحة {page + 1} من {total_pages} — الإجمالي: {len(rows)}",
            f"☁️ قناة التخزين: {cloud_count} | 💾 محلي: {local_count}",
            "",
        ]
        if not rows:
            lines.append("لا توجد ملفات محمّلة بعد. اضغط «🔍 فحص الآن» أولاً.")
            text = "\n".join(lines)
            markup = files_keyboard(count, 0, 1)
            try:
                if edit:
                    edit_message_text(self.bot_token, edit[0], edit[1], text, reply_markup=markup)
                else:
                    send_message(self.bot_token, chat_id, text, reply_markup=markup)
            except RuntimeError as e:
                if log_tg_error("send_files_page(empty)", e) != "MESSAGE_NOT_MODIFIED":
                    send_message(self.bot_token, chat_id, text, reply_markup=markup)
            return

        markup = files_keyboard(count, page, total_pages)
        try:
            if edit:
                edit_message_text(self.bot_token, edit[0], edit[1], "\n".join(lines).strip(), reply_markup=markup)
            else:
                send_message(self.bot_token, chat_id, "\n".join(lines).strip(), reply_markup=markup)
        except RuntimeError as e:
            if log_tg_error("send_files_page(header)", e) != "MESSAGE_NOT_MODIFIED":
                send_message(self.bot_token, chat_id, "\n".join(lines).strip(), reply_markup=markup)

        by_name = {}
        with self.lock:
            for it in self.latest.get("items", []):
                if it.get("local_path"):
                    by_name[Path(it["local_path"]).name] = it

        for row in slice_rows:
            item = by_name.get(
                Path(row["local_path"]).name if row.get("local_path") else row.get("file_name", ""),
                {
                    "title": row.get("title") or row.get("file_name") or "ملف PDF",
                    "source": row.get("source") or "ملف محمّل",
                    "category": row.get("category") or "أرشيف",
                    "url": row.get("url") or "",
                    "date": (row.get("saved_at") or "")[:10] or "—",
                    "sha256": row.get("digest") or "",
                    "storage_link": row.get("storage_link") or "",
                    "fallback_reason": row.get("fallback_reason") or "",
                },
            )
            self.deliver_stored_file(chat_id, item, row)
            time.sleep(0.5)

    def handle_callback(self, chat_id: str, callback_query: dict):
        cb_id = callback_query.get("id", "")
        data = safe_text(callback_query.get("data", ""))
        msg = callback_query.get("message") or {}
        message_id = msg.get("message_id")
        edit = (chat_id, message_id) if message_id else None

        if str(chat_id) != str(self.chat_id):
            try:
                answer_callback(self.bot_token, cb_id)
            except Exception:
                pass
            return

        try:
            answer_callback(self.bot_token, cb_id)
        except Exception as e:
            if log_tg_error("answerCallbackQuery", e) != "QUERY_TOO_OLD":
                pass

        if data in ("arch:noop", "files:noop"):
            return

        parts = data.split(":")
        if len(parts) >= 3 and parts[0] == "arch" and parts[1] in ("all", "new"):
            try:
                page = int(parts[2])
            except ValueError:
                page = 0
            self.send_archive_page(chat_id, mode=parts[1], page=page, edit=edit)
            return

        if len(parts) >= 4 and parts[0] == "files" and parts[1] == "page":
            try:
                page, count = int(parts[2]), int(parts[3])
            except ValueError:
                page, count = 0, 5
            self.send_files_page(chat_id, count=count, page=page, edit=edit)
            return

        if len(parts) >= 3 and parts[0] == "files" and parts[1] == "count":
            try:
                count = int(parts[2])
            except ValueError:
                count = 5
            self.send_files_page(chat_id, count=count, page=0, edit=edit)
            return

        logger.warning("Unknown callback data: %s", data)

    def post_init(self):
        try:
            tg_api(self.bot_token, "deleteMyCommands", payload={}, timeout=20)
            logger.info("Telegram command menu deleted (deleteMyCommands).")
        except Exception as e:
            log_tg_error("deleteMyCommands", e)
        self.check_storage_access()
        try:
            self.show_welcome(self.chat_id)
            logger.info("Welcome message with MAIN_KEYBOARD sent.")
        except Exception as e:
            log_tg_error("show_welcome", e)

    def poll_updates_loop(self):
        logger.info("Update loop started (buttons + callbacks only).")
        while not self.stop_event.is_set():
            try:
                offset = int(self.state.get("last_update_id", 0) or 0) + 1
                resp = tg_api(
                    self.bot_token,
                    "getUpdates",
                    payload={"timeout": 25, "offset": offset, "allowed_updates": ["message", "callback_query"]},
                    timeout=35,
                )
                for upd in resp.get("result", []):
                    upd_id = int(upd.get("update_id", 0) or 0)
                    if upd_id > int(self.state.get("last_update_id", 0) or 0):
                        self.state["last_update_id"] = upd_id
                        save_state(self.state)

                    cb = upd.get("callback_query")
                    if cb:
                        chat_id = str((cb.get("from") or {}).get("id", "") or self.chat_id)
                        try:
                            self.handle_callback(chat_id, cb)
                        except Exception as e:
                            logger.exception("Callback handling error: %s", e)
                        continue

                    msg = upd.get("message") or {}
                    chat = msg.get("chat") or {}
                    chat_id = str(chat.get("id", ""))
                    text = msg.get("text", "")
                    if not chat_id or not text:
                        continue
                    try:
                        self.handle_buttons(chat_id, text)
                    except Exception as e:
                        logger.exception("Button handling error: %s", e)
                        try:
                            send_message(self.bot_token, chat_id, "⚠️ حصل خطأ أثناء تنفيذ الطلب.", reply_markup=MAIN_KEYBOARD)
                        except Exception:
                            pass
            except Exception as e:
                log_tg_error("getUpdates", e)
                time.sleep(3)

    def monitor_loop(self):
        logger.info("Monitor loop started. interval=%ss", self.poll_seconds)
        try:
            result = self.scan_sources(send_new=False, notify_chat=self.chat_id)
            logger.info("Initial scan done. found=%s new=%s", result["found"], result["new"])
        except Exception as e:
            logger.warning("Initial scan error: %s", e)

        while not self.stop_event.is_set():
            for _ in range(max(1, self.poll_seconds)):
                if self.stop_event.is_set():
                    return
                time.sleep(1)
            try:
                result = self.scan_sources(send_new=True, notify_chat=self.chat_id)
                logger.info("Monitor cycle done. found=%s new=%s", result["found"], result["new"])
            except Exception as e:
                logger.exception("Monitor cycle error: %s", e)

    def run(self):
        logger.info(
            "Bot starting. chat_id=%s storage_chat_id=%s storage_mirror=%s",
            self.chat_id, self.storage_chat_id, self.storage_mirror,
        )
        self.post_init()
        t = threading.Thread(target=self.monitor_loop, daemon=True)
        t.start()
        self.poll_updates_loop()


def main():
    bot = Bot()
    bot.run()


if __name__ == "__main__":
    main()
