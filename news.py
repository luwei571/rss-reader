#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Daily RSS reader: fetch feeds, dedupe, render a static site into docs/.

Run locally:   python news.py
Rebuild only:  python news.py --render-only
"""

from __future__ import annotations

import argparse
import calendar
import difflib
import gzip
import hashlib
import html
import json
import re
import shutil
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

import feedparser
import requests

ROOT = Path(__file__).resolve().parent
TEMPLATES = ROOT / "templates"
DOCS = ROOT / "docs"
DATA_DIR = DOCS / "data"
DIGEST_DIR = DOCS / "d"
SEEN_FILE = ROOT / "seen.json"
SOURCES_FILE = ROOT / "sources.json"
HEALTH_FILE = DATA_DIR / "source-health.json"

CST = timezone(timedelta(hours=8))
WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 DailyRSSReader/1.0"
)

MAX_AGE_HOURS = 72        # 初次运行时忽略超过 72 小时的旧文章
SEEN_DAYS = 30            # seen.json 保留天数
TITLE_MEMORY_DAYS = 10    # 跨天标题查重窗口
SUMMARY_LIMIT = 260       # 摘要最多保留的字符数（可在 sources.json 的 site.summary_limit 覆盖）
MAX_DAYS_SHOWN = 30       # 侧栏归档最多显示的日期数
MAX_FEED_BYTES = 5 * 1024 * 1024  # 单个 RSS 响应体积上限（5 MB）
MAX_HTML_BYTES = 2 * 1024 * 1024  # 单篇网页/首页响应体积上限（2 MB）
MAX_WP_JSON_BYTES = 12 * 1024 * 1024  # WordPress REST 单页响应上限
MAX_SITEMAP_BYTES = 12 * 1024 * 1024  # 单个 sitemap 响应上限
MAX_BACKFILL_ARTICLES = 3000      # 单次全量抓取最多收录的文章数（安全上限）
MAX_SITEMAP_FILES = 60            # 最多展开的 sitemap 文件数
MAX_SITEMAP_URLS = 20000          # 从 sitemap 读到的 URL 上限
BACKFILL_WORKERS = 4              # 回填时并发抓取文章的线程数

FEED_PATHS = [
    "feed/", "feed", "rss.xml", "rss", "atom.xml", "index.xml",
    "feed.xml", "atom", "rss/", "feed/atom/", "?feed=rss2",
]
SITEMAP_PATHS = [
    "sitemap.xml", "sitemap_index.xml", "sitemap-index.xml",
    "wp-sitemap.xml", "sitemap-posts.xml", "post-sitemap.xml",
]
LISTING_PATHS = ["archive", "archives", "posts", "articles", "blog", "journals"]

# 判断「不是文章」的路径片段（栏目/功能页），用于筛选 sitemap 与归档链接
NON_ARTICLE_SEGMENTS = {
    "about", "about-us", "about.html", "contact", "contact-us", "contact.html",
    "privacy", "privacy-policy", "privacy.html", "terms", "terms-of-service",
    "terms.html", "cookie", "cookies", "disclaimer", "legal", "login", "logout",
    "register", "signup", "signin", "search", "tag", "tags", "category",
    "categories", "author", "authors", "archive", "archives", "page", "pages",
    "feed", "rss", "sitemap", "wp-login.php", "wp-admin", "comments", "comment",
    "cart", "shop", "account", "user", "users", "members", "guestbook", "links",
    "friends", "advertise", "sponsor", "donate", "message", "messages",
    "404", "403", "500", "admin", "comment-admin", "dashboard", "manage",
    "panel", "cpanel", "phpmyadmin", "robots",
}
ASSET_EXTS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".css", ".js",
    ".json", ".xml", ".pdf", ".zip", ".rar", ".7z", ".mp3", ".mp4", ".webm",
    ".woff", ".woff2", ".ttf", ".eot", ".map",
}

TRACKING_RE = re.compile(
    r"^(utm_|spm|from|share|ref|source|fbclid|gclid|mc_cid|mc_eid|yclid)", re.I
)


# --------------------------------------------------------------------------
# 文本 / 时间工具
# --------------------------------------------------------------------------

def esc(value) -> str:
    return html.escape(str(value or ""), quote=True)


def is_safe_url(url: str) -> bool:
    """只允许 http/https 链接，防止 javascript:/data: 等协议进入页面和 feed。"""
    try:
        p = urlsplit((url or "").strip())
    except ValueError:
        return False
    return p.scheme.lower() in ("http", "https") and bool(p.netloc)


def now_cst() -> datetime:
    return datetime.now(CST)


def norm_url(url: str) -> str:
    """URL 归一：去协议、www、跟踪参数、锚点、末尾斜杠。"""
    raw = (url or "").strip()
    try:
        p = urlsplit(raw)
    except ValueError:
        return raw.lower()
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    query = urlencode(
        [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
         if not TRACKING_RE.match(k)]
    )
    path = p.path.rstrip("/") or "/"
    return f"{host}{path}" + (f"?{query}" if query else "")


def norm_title(title: str) -> str:
    """标题归一：去掉来源前缀/竖线后缀/标点空格，转小写。"""
    t = html.unescape(title or "")
    t = re.split(r"[|｜]", t)[0]
    t = re.sub(r"^[【\[（(][^】\]）)]{1,10}[】\]）)]\s*", "", t)
    t = re.sub(r"[\W_]+", "", t, flags=re.UNICODE)
    return t.lower()


def _bigrams(s: str) -> set:
    return {s[i:i + 2] for i in range(len(s) - 1)} or {s}


def titles_similar(a: str, b: str) -> bool:
    """a/b 为 norm_title 之后的字符串。"""
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) < 6:
        return False
    if len(short) >= 8 and short in long_:
        return True
    ba, bb = _bigrams(a), _bigrams(b)
    jac = len(ba & bb) / len(ba | bb)
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    return jac >= 0.62 or ratio >= 0.82


TAIL_BOILERPLATE_RE = re.compile(
    r"[\s\u3000]*(查看全文|阅读全文|阅读原文|查看原文|继续阅读|点击查看|全文阅读|Read more|Read More|Continue reading)"
    r"[\s\u3000»›>…\.。!！]*$"
)


def html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw or "")
    text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    for _ in range(3):  # 去掉末尾的「查看全文」之类套话
        cleaned = TAIL_BOILERPLATE_RE.sub("", text)
        if cleaned == text:
            break
        text = cleaned.strip()
    return text


def truncate_summary(text: str, limit: int) -> str:
    if limit and len(text) > limit:
        return text[:limit].rstrip() + "…"
    return text


def clean_summary(entry, limit: int = SUMMARY_LIMIT) -> str:
    raw = entry.get("summary") or ""
    if not raw:
        content = entry.get("content") or []
        if content:
            raw = content[0].get("value", "")
    return truncate_summary(html_to_text(raw), limit)


def entry_published(entry, fallback: float) -> float:
    for key in ("published_parsed", "updated_parsed"):
        st = entry.get(key)
        if st:
            try:
                return float(calendar.timegm(st))
            except Exception:
                pass
    return fallback


def parse_datetime_value(value, default_tz=CST) -> int:
    """把 ISO / RFC 日期字符串解析成 Unix 时间戳；解析失败返回 0。"""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:  # 毫秒时间戳
            ts /= 1000.0
        return int(ts) if ts > 0 else 0
    s = str(value).strip()
    if not s or s.startswith("0000"):
        return 0
    # 中文日期：2026年6月3日 09:24
    s = re.sub(r"(\d{4})年(\d{1,2})月(\d{1,2})日?", r"\1-\2-\3", s)
    if re.search(r"\d{1,2}:\d{2}", s):
        s = s.strip()
    # 纯数字时间戳
    if re.fullmatch(r"\d{10,13}", s):
        return parse_datetime_value(int(s), default_tz)
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return int(dt.timestamp())
    except Exception:
        pass
    s2 = s.replace("Z", "+00:00").replace("z", "+00:00")
    try:
        dt = datetime.fromisoformat(s2)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return int(dt.timestamp())
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S",
                "%Y/%m/%d %H:%M", "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=default_tz)
            return int(dt.timestamp())
        except Exception:
            continue
    return 0


def date_from_url(url: str) -> int:
    """从常见日期型 URL（/2024/12/25/slug/ 或 /2024-12-25/）提取日期，取当天中午。"""
    try:
        path = urlsplit(url).path
    except ValueError:
        return 0
    m = re.search(r"/(19|20)(\d{2})[/-](\d{1,2})[/-](\d{1,2})(?:/|$)", path)
    if m:
        try:
            dt = datetime(int(m.group(1) + m.group(2)), int(m.group(3)), int(m.group(4)), 12, 0, tzinfo=CST)
            return int(dt.timestamp())
        except ValueError:
            return 0
    m = re.search(r"/(19|20)(\d{2})[/-](\d{1,2})/", path)
    if m:
        try:
            dt = datetime(int(m.group(1) + m.group(2)), int(m.group(3)), 1, 12, 0, tzinfo=CST)
            return int(dt.timestamp())
        except ValueError:
            return 0
    return 0


# --------------------------------------------------------------------------
# 读写
# --------------------------------------------------------------------------

def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[warn] 读取 {path.name} 失败: {exc}", file=sys.stderr)
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


# --------------------------------------------------------------------------
# 抓取 + 去重
# --------------------------------------------------------------------------

def fetch_feed(url: str):
    with requests.get(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.8",
        },
        timeout=20,
        stream=True,
    ) as resp:
        resp.raise_for_status()
        chunks = []
        size = 0
        for chunk in resp.iter_content(chunk_size=65536):
            if not chunk:
                continue
            size += len(chunk)
            if size > MAX_FEED_BYTES:
                raise ValueError(f"RSS 响应超过 {MAX_FEED_BYTES // (1024 * 1024)}MB 上限，已中止")
            chunks.append(chunk)
    return feedparser.parse(b"".join(chunks))


# --------------------------------------------------------------------------
# 通用 HTTP / HTML 解析（供全站抓取与自动发现使用）
# --------------------------------------------------------------------------

def http_get(url: str, max_bytes: int = MAX_HTML_BYTES, timeout: int = 20,
             accept: str = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
             retries: int = 0) -> dict:
    """GET 一个有大小上限的响应；不抛异常，统一返回 dict。"""
    last_err = ""
    for attempt in range(retries + 1):
        try:
            if not is_safe_url(url):
                return {"error": "不支持的链接协议"}
            with requests.get(
                url,
                headers={"User-Agent": UA, "Accept": accept},
                timeout=timeout,
                stream=True,
                allow_redirects=True,
            ) as resp:
                chunks = []
                size = 0
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > max_bytes:
                        return {
                            "url": resp.url, "status": resp.status_code,
                            "headers": {k.lower(): v for k, v in resp.headers.items()},
                            "content_type": resp.headers.get("Content-Type", ""),
                            "error": f"响应超过 {max_bytes // (1024 * 1024) or 1}MB 上限",
                        }
                    chunks.append(chunk)
                return {
                    "url": resp.url,
                    "status": resp.status_code,
                    "headers": {k.lower(): v for k, v in resp.headers.items()},
                    "content_type": resp.headers.get("Content-Type", ""),
                    "body": b"".join(chunks),
                }
        except Exception as exc:
            last_err = str(exc)
            if attempt < retries:
                time.sleep(1.0)
    return {"error": last_err or "请求失败"}


def decode_body(body: bytes, content_type: str = "") -> str:
    """按响应头 / meta charset 解码 HTML，兜底 utf-8 与 gb18030。"""
    encodings = []
    m = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    if m:
        encodings.append(m.group(1))
    if body:
        m = re.search(rb"<meta[^>]+charset=[\"']?\s*([\w-]+)", body[:8192], re.I)
        if m:
            encodings.append(m.group(1).decode("ascii", "ignore"))
    encodings += ["utf-8", "gb18030"]
    seen = set()
    for enc in encodings:
        enc = (enc or "").strip().lower()
        if not enc or enc in seen or enc in ("iso-8859-1", "latin-1"):
            continue
        seen.add(enc)
        try:
            return body.decode(enc)
        except Exception:
            continue
    return body.decode("utf-8", errors="replace")


def looks_like_html(body: bytes, content_type: str = "") -> bool:
    if "html" in (content_type or "").lower():
        return True
    head = (body or b"")[:2048].lstrip().lower()
    return head.startswith(b"<!doctype html") or head.startswith(b"<html") or b"<html" in head[:512]


def fetch_feed_auto(url: str):
    """先按 feed 抓；如果给的是博客首页/HTML，自动发现页面里的 RSS/Atom 地址。"""
    res = http_get(
        url, max_bytes=MAX_FEED_BYTES, timeout=20,
        accept="application/rss+xml, application/atom+xml, application/xml;q=0.9, text/html;q=0.8, */*;q=0.5",
    )
    if res.get("error") or not res.get("status"):
        raise ValueError(res.get("error") or "请求失败")
    if res.get("status", 0) >= 400:
        raise ValueError(f"HTTP {res['status']}")
    body = res.get("body", b"")
    parsed = feedparser.parse(body)
    if parsed.entries and not looks_like_html(body, res.get("content_type", "")):
        return parsed
    if looks_like_html(body, res.get("content_type", "")):
        page_url = res.get("url") or url
        parser = parse_html_features(decode_body(body, res.get("content_type", "")))
        for cand in feed_candidates(parser, page_url, include_common=True):
            r2 = http_get(cand, max_bytes=MAX_FEED_BYTES, timeout=15,
                          accept="application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.5")
            if r2.get("error") or r2.get("status", 0) != 200:
                continue
            p2 = feedparser.parse(r2.get("body", b""))
            if p2.entries:
                return p2
    return parsed


class PageExtractor(HTMLParser):
    """轻量 HTML 解析：标题、meta、feed 链接、普通链接、段落、time、JSON-LD。"""

    SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "nav", "footer", "aside", "form"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.feeds = []          # [{href, title, type}]
        self.meta = {}           # property/name -> content
        self.links = []          # [{href, text, rel, in_article}]
        self.title_parts = []
        self.h1_parts = []
        self.paragraphs = []
        self.text_parts = []
        self.jsonld = []
        self.time_datetimes = []
        self.has_article_tag = False
        self._skip_depth = 0
        self._in_title = False
        self._in_h1 = False
        self._h1_buf = []
        self._p_depth = 0
        self._p_buf = []
        self._a_stack = []
        self._article_depth = 0
        self._in_jsonld = False
        self._jsonld_buf = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        ad = {str(k).lower(): (v if v is not None else "") for k, v in attrs}
        if tag == "script":
            if "ld+json" in ad.get("type", "").lower():
                self._in_jsonld = True
                self._jsonld_buf = []
            self._skip_depth += 1
            return
        if tag in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if tag == "meta":
            key = (ad.get("property") or ad.get("name") or "").strip().lower()
            if key and ad.get("content"):
                self.meta.setdefault(key, ad.get("content", "").strip())
            return
        if tag == "link":
            rel = ad.get("rel", "").lower()
            href = ad.get("href", "").strip()
            if href and "alternate" in rel.split():
                self.feeds.append({
                    "href": href,
                    "title": ad.get("title", ""),
                    "type": ad.get("type", "").lower(),
                })
            return
        if self._skip_depth > 0:
            return
        if tag == "article":
            self.has_article_tag = True
            self._article_depth += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "h1":
            self._in_h1 = True
            self._h1_buf = []
        elif tag == "p":
            if self._p_depth == 0:
                self._p_buf = []
            self._p_depth += 1
        elif tag == "br":
            if self._p_depth > 0:
                self._p_buf.append(" ")
        elif tag == "a":
            href = ad.get("href", "").strip()
            if href:
                self._a_stack.append({
                    "href": href,
                    "text": [],
                    "rel": ad.get("rel", "").lower(),
                    "in_article": self._article_depth > 0,
                })
        elif tag == "time":
            dtv = ad.get("datetime", "").strip()
            if dtv:
                self.time_datetimes.append(dtv)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() not in ("meta", "link", "br", "img", "input", "hr", "source", "wbr"):
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "script":
            if self._in_jsonld:
                raw = "".join(self._jsonld_buf).strip()
                if raw:
                    self.jsonld.append(raw)
                self._in_jsonld = False
                self._jsonld_buf = []
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if tag in self.SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if tag == "title":
            self._in_title = False
        elif tag == "h1":
            self._in_h1 = False
            txt = re.sub(r"\s+", " ", "".join(self._h1_buf)).strip()
            if txt and not self.h1_parts:
                self.h1_parts.append(txt)
        elif tag == "p":
            if self._p_depth > 0:
                self._p_depth -= 1
                if self._p_depth == 0:
                    txt = re.sub(r"\s+", " ", "".join(self._p_buf)).strip()
                    if txt:
                        self.paragraphs.append(txt)
        elif tag == "article":
            if self._article_depth > 0:
                self._article_depth -= 1
        elif tag == "a":
            if self._a_stack:
                cur = self._a_stack.pop()
                cur["text"] = re.sub(r"\s+", " ", "".join(cur["text"])).strip()
                self.links.append(cur)

    def handle_data(self, data):
        if self._in_jsonld:
            self._jsonld_buf.append(data)
        if self._skip_depth > 0:
            return
        if data and data.strip():
            self.text_parts.append(data)
        if self._in_title:
            self.title_parts.append(data)
        if self._in_h1:
            self._h1_buf.append(data)
        if self._p_depth > 0:
            self._p_buf.append(data)
        for a in self._a_stack:
            a["text"].append(data)

    def all_text(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self.text_parts)).strip()


def parse_html_features(text: str) -> PageExtractor:
    p = PageExtractor()
    try:
        p.feed(text or "")
        p.close()
    except Exception:
        pass
    return p


def _iter_jsonld(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _iter_jsonld(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _iter_jsonld(v)


def metadata_from_parser(parser: PageExtractor, url: str, summary_limit: int, lastmod: str = "") -> dict:
    meta = parser.meta
    title = (meta.get("og:title") or meta.get("twitter:title") or
             (parser.h1_parts[0] if parser.h1_parts else "") or
             re.sub(r"\s+", " ", "".join(parser.title_parts)).strip())
    title = html_to_text(title)

    ld_date = ""
    ld_desc = ""
    ld_title = ""
    ld_article = False
    for raw in parser.jsonld:
        try:
            data = json.loads(raw)
        except Exception:
            continue
        for obj in _iter_jsonld(data):
            typ = obj.get("@type")
            types = typ if isinstance(typ, list) else [typ]
            if any(str(t).lower() in ("article", "blogposting", "newsarticle", "posting", "socialmediaposting")
                   for t in types if t):
                ld_article = True
                if not ld_title and isinstance(obj.get("headline"), str):
                    ld_title = obj.get("headline")
                if not ld_date:
                    ld_date = obj.get("datePublished") or obj.get("dateCreated") or ""
                if not ld_desc and isinstance(obj.get("description"), str):
                    ld_desc = obj.get("description")
    if ld_title and not title:
        title = html_to_text(ld_title)

    pub_raw = (meta.get("article:published_time") or meta.get("datepublished") or
               meta.get("pubdate") or meta.get("publishdate") or meta.get("date") or ld_date)
    pub_ts = parse_datetime_value(pub_raw)
    if not pub_ts:
        for dtv in parser.time_datetimes:
            pub_ts = parse_datetime_value(dtv)
            if pub_ts:
                break
    if not pub_ts:
        page_text = parser.all_text()[:12000]
        m = re.search(
            r"(?:发布时间|发布于|发表于|发布日期|文章日期|时间|日期)\s*[：:]?\s*"
            r"((?:19|20)\d{2}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*日?"
            r"(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)",
            page_text,
        )
        if not m:
            m = re.search(
                r"((?:19|20)\d{2}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*\d{1,2}"
                r"(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)",
                page_text,
            )
        if m:
            pub_ts = parse_datetime_value(re.sub(r"\s+", " ", m.group(1)).strip())
    if not pub_ts:
        pub_ts = date_from_url(url)
    if not pub_ts and lastmod:
        pub_ts = parse_datetime_value(lastmod)

    desc = (meta.get("og:description") or meta.get("description") or
            meta.get("twitter:description") or ld_desc or "")
    text = html_to_text(desc) if desc else ""
    if len(text) < 40 and parser.paragraphs:
        extra = " ".join(parser.paragraphs[:3])
        text = (text + " " + extra).strip() if text else extra
    summary = truncate_summary(text, summary_limit) if text else ""

    og_type = (meta.get("og:type") or "").lower()
    has_signal = bool(
        parser.has_article_tag or ld_article or og_type in ("article", "blogposting") or
        bool(pub_raw) or bool(parser.time_datetimes)
    )
    return {
        "title": title,
        "summary": summary,
        "published": int(pub_ts or 0),
        "has_signal": has_signal,
        "feeds": parser.feeds,
        "links": parser.links,
    }


def _url_path(url: str):
    try:
        p = urlsplit(url)
        return p, [unquote(s) for s in p.path.split("/") if s]
    except Exception:
        return None, []


def is_non_article_url(url: str) -> bool:
    p, segs = _url_path(url)
    if p is None:
        return True
    path = p.path.lower()
    if path in ("", "/"):
        return True
    low_segs = [s.lower() for s in segs]
    for seg in low_segs:
        stem = seg.rsplit(".", 1)[0] if "." in seg else seg
        if seg in NON_ARTICLE_SEGMENTS or stem in NON_ARTICLE_SEGMENTS:
            return True
        if re.fullmatch(r"(about|contact|privacy|terms)([-_].*)?", stem):
            return True
    if len(low_segs) == 1:
        only = low_segs[0].rsplit(".", 1)[0] if "." in low_segs[0] else low_segs[0]
        if only in {"post", "posts", "article", "articles", "blog", "blogs",
                    "note", "notes", "journal", "journals", "photo", "photos",
                    "video", "videos", "album", "albums"}:
            return True
    if re.search(r"/(page|paged)/\d+", path):
        return True
    if re.search(r"/(19|20)\d{2}(/\d{1,2})?/?$", path):
        return True
    if any(path.endswith(ext) for ext in ASSET_EXTS):
        return True
    q = p.query.lower()
    if re.search(r"(^|&)(s|search|paged|page|cat|tag|author|replytocom|feed)=", q):
        return True
    return False


def looks_like_article_url(url: str) -> bool:
    if is_non_article_url(url):
        return False
    p, segs = _url_path(url)
    path = p.path.lower()
    if re.search(r"/(19|20)\d{2}/\d{1,2}/\d{1,2}/", path):
        return True
    if re.search(r"/(19|20)\d{2}/\d{1,2}/[^/]+", path):
        return True
    if re.search(r"/archives?/\d+", path) or re.search(r"/(post|posts|article|articles|journals?)/\d+", path):
        return True
    if re.search(r"/\d{4}-\d{2}-\d{2}/", path):
        return True
    return False


def shape_tokens(url: str) -> tuple:
    """把 URL 路径拆成可比较的 token：固定栏目名保留，数字/日期/ID 归类，忽略锚点与查询参数。"""
    try:
        p = urlsplit(url)
    except Exception:
        return ()
    tokens = []
    for raw in p.path.split("/"):
        if not raw:
            continue
        s = unquote(raw).strip().lower()
        if re.fullmatch(r"(19|20)\d{2}", s):
            tokens.append(":yyyy")
        elif re.fullmatch(r"\d{1,2}", s):
            tokens.append(":num")
        elif re.fullmatch(r"\d+", s):
            tokens.append(":num")
        elif re.fullmatch(r"(19|20)\d{2}[-_]?\d{2}[-_]?\d{2}", s):
            tokens.append(":date")
        elif re.fullmatch(r"[0-9a-f]{8,}", s):
            tokens.append(":hex")
        else:
            tokens.append(s)
    return tuple(tokens)


def build_shape_patterns(feed_articles: list) -> set:
    """用最新 feed 文章反推链接模式；相同位置的固定栏目名保留，变化的部分用 :slug 通配。"""
    token_list = [shape_tokens(a.get("url", "")) for a in feed_articles]
    token_list = [t for t in token_list if t]
    patterns = set()
    for toks in token_list:
        pat = []
        same_len = [t for t in token_list if len(t) == len(toks)]
        for j, tok in enumerate(toks):
            if tok.startswith(":"):
                pat.append(tok)
                continue
            if len(same_len) == 1 and j == len(toks) - 1:
                pat.append(":slug")
                continue
            values = {t[j] for t in same_len if j < len(t)}
            if len(values) == 1:
                pat.append(tok)
            else:
                pat.append(":slug")
        patterns.add(tuple(pat))
    return patterns


def match_shape_pattern(url: str, patterns: set) -> tuple | None:
    toks = shape_tokens(url)
    if not toks:
        return None
    for pat in patterns:
        if len(pat) != len(toks):
            continue
        ok = True
        for tok, p in zip(toks, pat):
            if p == ":slug":
                if tok.startswith(":"):
                    ok = False
                    break
            elif p == ":num":
                if not tok.startswith(":"):
                    ok = False
                    break
            elif tok != p:
                ok = False
                break
        if ok:
            return pat
    return None


def pattern_is_specific(pattern: tuple) -> bool:
    """链接模式是否足够具体，能直接当文章链接；单段通配（/:slug）不够具体。"""
    if not pattern:
        return False
    if len(pattern) >= 2:
        return True
    return pattern[0] not in (":slug",)


def feed_candidates(parser: PageExtractor | None, page_url: str, include_common: bool = True) -> list[str]:
    out = []
    seen = set()

    def add(href: str):
        if not href:
            return
        u = urljoin(page_url, html.unescape(href.strip()))
        if not is_safe_url(u):
            return
        low = u.lower()
        if "comment" in low or "评论" in low:
            return
        nu = norm_url(u)
        if nu not in seen:
            seen.add(nu)
            out.append(u)

    if parser:
        for f in parser.feeds:
            href = f.get("href", "")
            typ = f.get("type", "").lower()
            title = f.get("title", "").lower()
            low = href.lower()
            if any(x in low for x in ("comment", "comments", "wp-json", "json", "oembed")):
                continue
            if "comment" in title or "评论" in title:
                continue
            if typ and not any(x in typ for x in ("rss", "atom", "xml")):
                continue
            add(href)
    if include_common:
        p = urlsplit(page_url)
        bases = []
        if p.path.endswith("/"):
            base_path = p.path
        elif "." in (p.path.rsplit("/", 1)[-1] if p.path else ""):
            base_path = p.path.rsplit("/", 1)[0] + "/"
        else:
            base_path = (p.path + "/") if p.path else "/"
        origin = f"{p.scheme}://{p.netloc}/"
        bases.append(urlunsplit((p.scheme, p.netloc, base_path, "", "")))
        if origin not in bases:
            bases.append(origin)
        for base in bases:
            for path in FEED_PATHS:
                if path.startswith("?"):
                    add(base.rstrip("/") + "/" + path)
                else:
                    add(urljoin(base, path))
    return out[:16]


def _health_entry(prev, src: dict, status: str, error: str, entries_count: int,
                  new_items: int, duration_ms: int, now_iso: str, run_date: str) -> dict:
    prev = prev if isinstance(prev, dict) else {}
    history = [
        h for h in (prev.get("history") or [])
        if isinstance(h, dict) and h.get("date") != run_date
    ]
    history.append({
        "date": run_date,
        "status": status,
        "new": int(new_items or 0),
        "entries": int(entries_count or 0),
        "ms": int(duration_ms or 0),
    })
    if status == "ok":
        consecutive = 0
        last_success = now_iso
    else:
        consecutive = int(prev.get("consecutive_failures") or 0) + 1
        last_success = prev.get("last_success_at") or ""
    return {
        "name": src.get("name", ""),
        "url": src.get("url", ""),
        "category": src.get("category") or "资讯",
        "status": status,
        "error": (error or "")[:300],
        "last_attempt_at": now_iso,
        "last_success_at": last_success,
        "duration_ms": int(duration_ms or 0),
        "entries": int(entries_count or 0),
        "new_items": int(new_items or 0),
        "consecutive_failures": consecutive,
        "history": history[-30:],
    }


def collect(config, seen, now_ts: float, run_date: str) -> None:
    recent_titles = [
        t["t"] for t in seen.get("titles", [])
        if now_ts - t.get("ts", 0) <= TITLE_MEMORY_DAYS * 86400
    ]
    seen_urls = seen.setdefault("urls", {})
    saved_titles = seen.setdefault("titles", [])
    summary_limit = int((config.get("site") or {}).get("summary_limit", SUMMARY_LIMIT) or SUMMARY_LIMIT)
    fresh_summaries = {}  # 本次抓到的每条 URL → 最新摘要（用于给当天已有条目补充更长摘要）

    day_path = DATA_DIR / f"{run_date}.json"
    day = load_json(day_path, {"date": run_date, "items": []})
    items = day.get("items", [])

    # 来源健康：记录每个源本次抓取的状态、耗时、新增条数与连续失败次数
    previous_health = load_json(HEALTH_FILE, {})
    previous_sources = previous_health.get("sources") if isinstance(previous_health, dict) else {}
    if not isinstance(previous_sources, dict):
        previous_sources = {}
    health_sources = {}
    health_statuses = []
    health_new_total = 0
    run_t0 = time.perf_counter()
    run_started_iso = now_cst().isoformat(timespec="seconds")

    for src in config["sources"]:
        name = src["name"]
        url = src["url"]
        category = src.get("category", "资讯")
        limit = int(src.get("limit", 6))
        t0 = time.perf_counter()
        entries = []
        kept = 0
        status = "failed"
        error = ""

        try:
            feed = fetch_feed_auto(url)
            entries = feed.entries or []
            if not entries:
                status = "empty"
                error = "没有解析到条目"
                print(f"[warn] {name} 没有解析到条目")
            else:
                status = "ok"
                for entry in entries:
                    link = (entry.get("link") or "").strip()
                    if link and not is_safe_url(link):
                        print(f"[warn] {name} 跳过非 http(s) 链接: {link[:80]}")
                        continue
                    if link:
                        fresh_summaries[norm_url(link)] = clean_summary(entry, summary_limit)

                # 只取每个源当前最新的 limit 条：源顺序默认按发布时间倒序。
                # 这样同一天重复运行是幂等的——不会把更早的旧文回填进来，
                # 但当天新发布的文章会进入最新 N 条并被追加。
                for entry in entries[:limit]:
                    title = (entry.get("title") or "").strip()
                    link = (entry.get("link") or "").strip()
                    if not title or not link:
                        continue
                    if not is_safe_url(link):
                        continue

                    pub = entry_published(entry, now_ts)
                    if pub < now_ts - MAX_AGE_HOURS * 3600:
                        continue
                    if pub > now_ts + 86400:
                        pub = now_ts

                    nu = norm_url(link)
                    if nu in seen_urls:
                        continue

                    nt = norm_title(title)

                    # 跨天查重：标题相似就当作已经读过的同一件事
                    if any(titles_similar(nt, rt) for rt in recent_titles):
                        seen_urls[nu] = now_ts
                        continue

                    # 当天聚合：相近标题合并到一条，记录其他来源
                    matched = next(
                        (it for it in items if titles_similar(nt, norm_title(it["title"]))),
                        None,
                    )
                    if matched is not None:
                        if name != matched["source"] and name not in matched.get("also", []):
                            matched.setdefault("also", []).append(name)
                        seen_urls[nu] = now_ts
                        kept += 1
                        continue

                    items.append({
                        "title": title,
                        "url": link,
                        "source": name,
                        "category": category,
                        "summary": clean_summary(entry, summary_limit),
                        "published": int(pub),
                        "also": [],
                    })
                    recent_titles.append(nt)
                    saved_titles.append({"t": nt, "ts": now_ts})
                    seen_urls[nu] = now_ts
                    kept += 1

                print(f"[ok] {name}: 新增 {kept} 条")
        except Exception as exc:
            status = "failed"
            error = str(exc) or "抓取失败"
            print(f"[warn] {name} 抓取失败: {exc}")

        duration_ms = int((time.perf_counter() - t0) * 1000)
        health_sources[name] = _health_entry(
            previous_sources.get(name), src, status, error,
            len(entries) if status == "ok" else 0, kept, duration_ms,
            now_cst().isoformat(timespec="seconds"), run_date,
        )
        health_statuses.append(status)
        health_new_total += kept

    # 当天已收录的条目：如果这次抓到的摘要更长（比如调大了 summary_limit），就顺手更新
    refreshed = 0
    for it in items:
        better = fresh_summaries.get(norm_url(it.get("url", "")))
        if better and len(better) > len(it.get("summary") or ""):
            it["summary"] = better
            refreshed += 1
    if refreshed:
        print(f"[ok] 摘要更新 {refreshed} 条")

    items.sort(key=lambda it: it.get("published", 0), reverse=True)
    day["items"] = items
    day["generated_at"] = now_cst().isoformat(timespec="seconds")
    save_json(day_path, day)

    finished_iso = now_cst().isoformat(timespec="seconds")
    save_json(HEALTH_FILE, {
        "generated_at": finished_iso,
        "last_run": {
            "date": run_date,
            "started_at": run_started_iso,
            "finished_at": finished_iso,
            "duration_ms": int((time.perf_counter() - run_t0) * 1000),
            "total": len(config["sources"]),
            "ok": health_statuses.count("ok"),
            "empty": health_statuses.count("empty"),
            "failed": health_statuses.count("failed"),
            "new_items": health_new_total,
        },
        "sources": health_sources,
    })


# --------------------------------------------------------------------------
# 全量抓取：自动发现（WordPress REST / RSS / sitemap / 归档页）
# --------------------------------------------------------------------------

def base_urls_for(url: str) -> list[str]:
    p = urlsplit(url)
    origin = f"{p.scheme}://{p.netloc}/"
    path = p.path or "/"
    if path.endswith("/"):
        base_path = path
    elif "." in path.rsplit("/", 1)[-1]:
        base_path = path.rsplit("/", 1)[0] + "/"
    else:
        base_path = path + "/"
    base = urlunsplit((p.scheme, p.netloc, base_path, "", ""))
    out = []
    for u in (base, origin):
        if u not in out:
            out.append(u)
    return out


def homepage_from_feed_url(feed_url: str) -> str:
    p = urlsplit(feed_url)
    path = p.path or "/"
    path = re.sub(r"/(feed|rss|atom|index\.xml|feed\.xml|rss\.xml|atom\.xml|rss/)(/.*)?$", "/", path, flags=re.I)
    if not path:
        path = "/"
    return urlunsplit((p.scheme, p.netloc, path, "", ""))


def same_site(a: str, b: str) -> bool:
    try:
        ha = urlsplit(a).netloc.lower()
        hb = urlsplit(b).netloc.lower()
        if ha.startswith("www."):
            ha = ha[4:]
        if hb.startswith("www."):
            hb = hb[4:]
        return ha == hb
    except Exception:
        return False


def strip_fragment(url: str) -> str:
    try:
        p = urlsplit(url)
        return urlunsplit((p.scheme, p.netloc, p.path, p.query, ""))
    except Exception:
        return url


def next_feed_link(parsed, current_url: str) -> str:
    feed = getattr(parsed, "feed", {}) or {}
    links = feed.get("links") or []
    for link in links:
        if not isinstance(link, dict):
            continue
        rel = link.get("rel") or ""
        if isinstance(rel, list):
            rel = " ".join(rel)
        if "next" in str(rel).lower().split():
            href = link.get("href")
            if href:
                return urljoin(current_url, href)
    return ""


def fetch_feed_pages(first_url: str, first_parsed, max_pages: int = 20) -> list:
    entries = list(getattr(first_parsed, "entries", None) or [])
    parsed = first_parsed
    cur_url = first_url
    seen = {norm_url(first_url)}
    for _ in range(max_pages - 1):
        nxt = next_feed_link(parsed, cur_url)
        if not nxt or not is_safe_url(nxt) or norm_url(nxt) in seen:
            break
        seen.add(norm_url(nxt))
        res = http_get(nxt, max_bytes=MAX_FEED_BYTES, timeout=15,
                       accept="application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.5")
        if res.get("error") or res.get("status", 0) != 200:
            break
        parsed = feedparser.parse(res.get("body", b""))
        page_entries = getattr(parsed, "entries", None) or []
        if not page_entries:
            break
        entries.extend(page_entries)
        cur_url = res.get("url") or nxt
    return entries


def find_feed_from_page(page_url: str, parser: PageExtractor):
    for cand in feed_candidates(parser, page_url, include_common=True):
        res = http_get(cand, max_bytes=MAX_FEED_BYTES, timeout=15,
                       accept="application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.5")
        if res.get("error") or res.get("status", 0) != 200:
            continue
        body = res.get("body", b"")
        parsed = feedparser.parse(body)
        if parsed.entries and not looks_like_html(body, res.get("content_type", "")):
            feed_url = res.get("url") or cand
            entries = fetch_feed_pages(feed_url, parsed)
            return feed_url, entries
    return "", []


def articles_from_feed_entries(entries, summary_limit: int) -> list:
    out = []
    seen = set()
    for entry in entries or []:
        link = (entry.get("link") or "").strip()
        if not link or not is_safe_url(link):
            continue
        nu = norm_url(link)
        if nu in seen:
            continue
        title = html_to_text(entry.get("title") or "")
        if not title:
            continue
        seen.add(nu)
        out.append({
            "title": title,
            "url": link,
            "summary": clean_summary(entry, summary_limit),
            "published": int(entry_published(entry, 0) or 0),
        })
    return out


def discover_wordpress(page_url: str, html_text: str, headers: dict,
                       max_articles: int, summary_limit: int) -> list:
    api_bases = []
    link_header = (headers or {}).get("link", "")
    for part in link_header.split(","):
        if 'rel="https://api.w.org/"' in part:
            m = re.search(r"<([^>]+)>", part)
            if m:
                api_bases.append(m.group(1))
    m = re.search(r"<link[^>]+rel=[\"']https://api\.w\.org/[\"'][^>]*>", html_text or "", re.I)
    if m:
        hm = re.search(r"href=[\"']([^\"']+)", m.group(0), re.I)
        if hm:
            api_bases.append(hm.group(1))
    for base in base_urls_for(page_url):
        api_bases.append(urljoin(base, "wp-json/"))
    endpoints = []
    seen_ep = set()
    for ab in api_bases:
        try:
            ab_abs = urljoin(page_url, ab)
        except Exception:
            continue
        ep = ab_abs.rstrip("/") + "/wp/v2/posts"
        if ep not in seen_ep:
            seen_ep.add(ep)
            endpoints.append(ep)

    fields = "link,title,date,date_gmt,excerpt"
    for endpoint in endpoints:
        def fetch_page(page_no):
            sep = "&" if "?" in endpoint else "?"
            u = f"{endpoint}{sep}per_page=100&page={page_no}&_fields={fields}"
            return http_get(u, max_bytes=MAX_WP_JSON_BYTES, timeout=20,
                            accept="application/json, */*;q=0.5", retries=0)

        res = fetch_page(1)
        if res.get("error") or res.get("status", 0) != 200:
            continue
        try:
            data = json.loads(decode_body(res.get("body", b""), res.get("content_type", "")))
        except Exception:
            continue
        if not isinstance(data, list) or not data or not isinstance(data[0], dict) or "link" not in data[0]:
            continue

        headers_r = res.get("headers", {})
        has_total = "x-wp-totalpages" in headers_r
        try:
            total_pages = int(headers_r.get("x-wp-totalpages", "1") or 1)
        except ValueError:
            total_pages = 1
        total_pages = max(1, min(total_pages, 200))
        if not has_total and len(data) < 100:
            total_pages = 1

        articles = []
        seen_urls = set()

        def consume(items):
            for it in items:
                if not isinstance(it, dict):
                    continue
                link = (it.get("link") or "").strip()
                if not link or not is_safe_url(link):
                    continue
                title_html = it.get("title", {}).get("rendered", "") if isinstance(it.get("title"), dict) else it.get("title", "")
                title = html_to_text(title_html or "")
                if not title:
                    continue
                nu = norm_url(link)
                if nu in seen_urls:
                    continue
                quote = it.get("excerpt", {}).get("rendered", "") if isinstance(it.get("excerpt"), dict) else ""
                summary = truncate_summary(html_to_text(quote or ""), summary_limit)
                date_gmt = (it.get("date_gmt") or "").strip().rstrip("Zz")
                pub = parse_datetime_value(date_gmt + "+00:00") if date_gmt else 0
                if not pub:
                    pub = parse_datetime_value(it.get("date"))
                if not pub:
                    pub = date_from_url(link)
                seen_urls.add(nu)
                articles.append({
                    "title": title, "url": link, "summary": summary,
                    "published": int(pub or 0),
                })

        consume(data)
        page_no = 1
        while page_no < total_pages and len(articles) < max_articles:
            page_no += 1
            r2 = fetch_page(page_no)
            if r2.get("error") or r2.get("status", 0) != 200:
                break
            try:
                more = json.loads(decode_body(r2.get("body", b""), r2.get("content_type", "")))
            except Exception:
                break
            if not isinstance(more, list) or not more:
                break
            consume(more)
        if articles:
            if len(articles) > max_articles:
                print(f"[warn] WordPress 接口共 {len(articles)} 篇，超过上限 {max_articles}，只取最新 {max_articles} 篇")
                articles = articles[:max_articles]
            print(f"[info] 检测到 WordPress REST 接口：{endpoint}（{len(articles)} 篇）")
            return articles
    return []


def extract_sitemap_xml(text: str):
    """返回 ('index', [child_sitemap_url]) 或 ('urlset', [(loc, lastmod)])。"""
    raw = (text or "").strip()
    try:
        root = ET.fromstring(raw.encode("utf-8"))
        kind = root.tag.rsplit("}", 1)[-1].lower()
        if kind == "sitemapindex":
            locs = []
            for el in root:
                if el.tag.rsplit("}", 1)[-1].lower() != "sitemap":
                    continue
                for child in el:
                    if child.tag.rsplit("}", 1)[-1].lower() == "loc" and child.text:
                        locs.append(child.text.strip())
            return "index", locs
        if kind == "urlset":
            items = []
            for el in root:
                if el.tag.rsplit("}", 1)[-1].lower() != "url":
                    continue
                loc = ""
                lastmod = ""
                for child in el:
                    cname = child.tag.rsplit("}", 1)[-1].lower()
                    if cname == "loc" and child.text:
                        loc = child.text.strip()
                    elif cname == "lastmod" and child.text:
                        lastmod = child.text.strip()
                if loc:
                    items.append((loc, lastmod))
            return "urlset", items
    except Exception:
        pass
    low = raw.lower()
    locs = re.findall(r"<loc>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</loc>", raw, re.I | re.S)
    locs = [html.unescape(x.strip()) for x in locs if x.strip()]
    if "<sitemapindex" in low:
        return "index", locs
    if "<urlset" in low:
        items = []
        for block in re.findall(r"<url\b[^>]*>(.*?)</url>", raw, re.I | re.S):
            lm = re.search(r"<lastmod>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</lastmod>", block, re.I | re.S)
            loc = re.search(r"<loc>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</loc>", block, re.I | re.S)
            if loc:
                items.append((html.unescape(loc.group(1).strip()), html.unescape(lm.group(1).strip()) if lm else ""))
        return "urlset", items
    return "", []


def discover_sitemap_urls(start_url: str, page_url: str, parser: PageExtractor | None) -> list:
    queue = []
    seen_seed = set()

    def add_seed(u: str):
        if not u:
            return
        u = strip_fragment(urljoin(page_url, u))
        if not is_safe_url(u):
            return
        nu = norm_url(u)
        if nu not in seen_seed:
            seen_seed.add(nu)
            queue.append(u)

    # robots.txt 里的 Sitemap 声明
    robots_urls = []
    for base in base_urls_for(page_url):
        ru = urljoin(base, "robots.txt")
        if ru not in robots_urls:
            robots_urls.append(ru)
    for ru in robots_urls:
        res = http_get(ru, max_bytes=256 * 1024, timeout=10, accept="text/plain,*/*;q=0.5", retries=0)
        if res.get("error") or res.get("status", 0) != 200:
            continue
        text = decode_body(res.get("body", b""), res.get("content_type", ""))
        for line in text.splitlines():
            if line.lower().strip().startswith("sitemap:"):
                add_seed(line.split(":", 1)[1].strip())

    low_input = (start_url or "").lower()
    if "sitemap" in low_input:
        add_seed(start_url)
    for base in base_urls_for(page_url):
        for path in SITEMAP_PATHS:
            add_seed(urljoin(base, path))

    seen_files = set()
    urls = {}
    files = 0
    while queue and files < MAX_SITEMAP_FILES and len(urls) < MAX_SITEMAP_URLS:
        u = queue.pop(0)
        nu = norm_url(u)
        if nu in seen_files:
            continue
        seen_files.add(nu)
        res = http_get(u, max_bytes=MAX_SITEMAP_BYTES, timeout=20,
                       accept="application/xml,text/xml,*/*;q=0.5", retries=0)
        if res.get("error") or res.get("status", 0) != 200:
            continue
        body = res.get("body", b"")
        if body[:2] == b"\x1f\x8b":
            try:
                body = gzip.decompress(body)
            except Exception:
                continue
        text = decode_body(body, res.get("content_type", ""))
        low = text.lower()
        if "<sitemapindex" not in low and "<urlset" not in low:
            continue
        files += 1
        kind, data = extract_sitemap_xml(text)
        if kind == "index":
            for loc in data:
                loc = urljoin(res.get("url") or u, html.unescape(loc.strip()))
                if is_safe_url(loc):
                    nloc = norm_url(loc)
                    if nloc not in seen_files:
                        queue.append(loc)
        elif kind == "urlset":
            for loc, lastmod in data:
                loc = html.unescape((loc or "").strip())
                if not is_safe_url(loc):
                    continue
                if any(urlsplit(loc).path.lower().endswith(ext) for ext in ASSET_EXTS):
                    continue
                nloc = norm_url(loc)
                if nloc not in urls:
                    urls[nloc] = (loc, (lastmod or "").strip())
                if len(urls) >= MAX_SITEMAP_URLS:
                    print(f"[warn] sitemap URL 超过 {MAX_SITEMAP_URLS} 条，只读取前 {MAX_SITEMAP_URLS} 条")
                    break
    if files:
        print(f"[info] 读取 {files} 个 sitemap，得到 {len(urls)} 个 URL")
    return list(urls.values())


def choose_sitemap_candidates(feed_articles: list, sitemap_items: list, max_articles: int) -> list:
    if not sitemap_items:
        return []
    feed_norms = {norm_url(a["url"]) for a in feed_articles}
    patterns = build_shape_patterns(feed_articles)
    out = []
    seen = set()

    def add(url, lastmod, trusted):
        nu = norm_url(url)
        if nu in feed_norms or nu in seen:
            return
        if is_non_article_url(url):
            return
        seen.add(nu)
        out.append((url, lastmod, trusted))

    if feed_articles:
        for url, lastmod in sitemap_items:
            pat = match_shape_pattern(url, patterns)
            if pat is not None:
                add(url, lastmod, pattern_is_specific(pat) or looks_like_article_url(url))
        if not out:
            for url, lastmod in sitemap_items:
                if looks_like_article_url(url):
                    add(url, lastmod, True)
    else:
        for url, lastmod in sitemap_items:
            add(url, lastmod, looks_like_article_url(url))

    if len(out) > max_articles:
        out.sort(key=lambda x: parse_datetime_value(x[1]) or 0, reverse=True)
        print(f"[warn] sitemap 候选文章 {len(out)} 篇，超过上限 {max_articles}，只取最近 {max_articles} 篇")
        out = out[:max_articles]
    return out


def fetch_articles_from_candidates(candidates: list, summary_limit: int, max_fetch: int) -> list:
    if not candidates or max_fetch <= 0:
        return []
    seen = set()
    uniq = []
    for url, lastmod, trusted in candidates:
        nu = norm_url(url)
        if nu in seen:
            continue
        seen.add(nu)
        uniq.append((url, lastmod, trusted))
    if len(uniq) > max_fetch:
        uniq.sort(key=lambda x: parse_datetime_value(x[1]) or 0, reverse=True)
        print(f"[warn] 待补抓文章 {len(uniq)} 篇，超过本次可抓上限 {max_fetch}，只取最近 {max_fetch} 篇")
        uniq = uniq[:max_fetch]

    def fetch_one(cand):
        url, lastmod, trusted = cand
        time.sleep(0.18)
        res = http_get(url, max_bytes=MAX_HTML_BYTES, timeout=15, retries=0)
        if res.get("error") or res.get("status", 0) != 200:
            return None
        text = decode_body(res.get("body", b""), res.get("content_type", ""))
        pr = parse_html_features(text)
        meta = metadata_from_parser(pr, res.get("url") or url, summary_limit, lastmod)
        if not meta["title"]:
            return None
        if not trusted:
            if not (meta["has_signal"] or looks_like_article_url(url) or len(meta["summary"]) >= 120):
                return None
        return {
            "title": meta["title"],
            "url": url,
            "summary": meta["summary"],
            "published": int(meta["published"] or 0),
        }

    results = []
    done = 0
    with ThreadPoolExecutor(max_workers=BACKFILL_WORKERS) as pool:
        futures = [pool.submit(fetch_one, c) for c in uniq]
        for fut in as_completed(futures):
            done += 1
            try:
                item = fut.result()
            except Exception:
                item = None
            if item:
                results.append(item)
            if done % 30 == 0:
                print(f"[info] 已解析文章页 {done}/{len(uniq)}")
    print(f"[info] 文章页解析完成：候选 {len(uniq)} 篇，成功 {len(results)} 篇")
    return results


def _is_listing_probe_url(url: str) -> bool:
    p, segs = _url_path(url)
    if p is None:
        return False
    path = p.path.lower()
    if path in ("", "/"):
        return False
    if any(path.endswith(ext) for ext in ASSET_EXTS):
        return False
    low_segs = [s.lower() for s in segs]
    for seg in low_segs:
        stem = seg.rsplit(".", 1)[0] if "." in seg else seg
        if stem in {
            "about", "contact", "privacy", "terms", "login", "logout", "register",
            "signup", "signin", "search", "wp-login.php", "wp-admin", "feed", "rss",
            "sitemap", "user", "users", "account", "cart", "shop", "comments",
        }:
            return False
    # 允许列表页常见参数 page / paged，但不跟评论/搜索参数
    q = p.query.lower()
    if q and re.search(r"(^|&)(s|search|replytocom|feed)=", q):
        return False
    if q and not re.search(r"(^|&)(page|paged)=", q) and len(parse_qsl(p.query, keep_blank_values=True)) > 1:
        return False
    return True


def _pagination_links(parser: PageExtractor, base_url: str) -> list:
    out = []
    for link in parser.links:
        href = (link.get("href") or "").strip()
        if not href:
            continue
        absu = strip_fragment(urljoin(base_url, href))
        if not is_safe_url(absu) or not same_site(absu, base_url):
            continue
        p = urlsplit(absu)
        text = (link.get("text") or "").strip().lower()
        rel = (link.get("rel") or "").lower().split()
        is_page = (
            "next" in rel
            or bool(re.search(r"(下一页|下页|后一页|更早|older|next|more posts|加载更多)", text))
            or bool(re.search(r"(^|&)(page|paged)=\d+", p.query.lower()))
            or bool(re.search(r"/page/\d+/?$", p.path.lower()))
        )
        if is_page:
            out.append(absu)
    return out


def crawl_archive_candidates(home_parser: PageExtractor, home_url: str,
                             feed_articles: list, max_articles: int) -> list:
    """从博客首页/归档/列表页找文章链接。

    有 feed 时优先用 feed 里的链接形状（如 /journals/N、/2024/12/slug/）匹配；
    没有 feed/sitemap 时退化为通用列表页遍历，靠文章页元数据过滤。
    """
    feed_norms = {norm_url(a["url"]) for a in feed_articles}
    patterns = build_shape_patterns(feed_articles)
    has_anchor = bool(patterns)
    articles = {}
    seen_pages = {norm_url(home_url)}
    probe_map = {}
    seen_probe = set()

    def collect_from_page(pr: PageExtractor, page_url: str):
        found = 0
        for link in pr.links:
            href = (link.get("href") or "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            absu = strip_fragment(urljoin(page_url, href))
            if not is_safe_url(absu) or not same_site(absu, home_url):
                continue
            if is_non_article_url(absu):
                continue
            p, segs = _url_path(absu)
            if not segs:
                continue
            if has_anchor:
                pat = match_shape_pattern(absu, patterns)
                if pat is None:
                    continue
                trusted = pattern_is_specific(pat) or looks_like_article_url(absu) or bool(link.get("in_article"))
            else:
                trusted = looks_like_article_url(absu) or bool(link.get("in_article"))
            nu = norm_url(absu)
            if nu in feed_norms:
                continue
            if nu not in articles:
                articles[nu] = (absu, "", trusted)
            found += 1
        return found

    # 首页自身先扫一遍
    try:
        collect_from_page(home_parser, home_url)
    except Exception:
        pass

    # 候选列表页：首页上的链接 + 常见归档路径；优先探测像「归档 / 全部文章」的链接
    def add_probe(u: str, link_text: str = ""):
        if not u:
            return
        u = strip_fragment(u)
        if not is_safe_url(u) or not same_site(u, home_url):
            return
        if not _is_listing_probe_url(u):
            return
        nu = norm_url(u)
        if nu in seen_pages or nu in seen_probe:
            return
        if has_anchor:
            pat = match_shape_pattern(u, patterns)
            if pat is not None and pattern_is_specific(pat):
                return  # 已经是明确的文章链接，不用当列表页探测
        seen_probe.add(nu)
        try:
            p = urlsplit(u)
            last = unquote(p.path.rstrip("/").rsplit("/", 1)[-1]).lower() if p.path.strip("/") else ""
        except Exception:
            last = ""
        hint = (link_text or "") + " " + (u or "")
        score = 0 if (last in LISTING_PATHS or re.search(r"归档|全部|所有文章|文章列表|archive|journals|posts|articles", hint, re.I)) else 1
        probe_map[nu] = (score, u)

    for link in home_parser.links:
        href = (link.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        absu = urljoin(home_url, href)
        p = urlsplit(absu)
        if p.query and re.search(r"(^|&)(page|paged)=\d+", p.query.lower()):
            continue
        add_probe(absu, link.get("text") or "")
    for base in base_urls_for(home_url):
        for path in LISTING_PATHS:
            add_probe(urljoin(base, path))
    # 探测页限制，避免爬到大量栏目；按优先级排序
    queue = [u for _, u in sorted(probe_map.values(), key=lambda x: x[0])][:28]

    pages_fetched = 0
    max_pages = 42
    while queue and pages_fetched < max_pages:
        pu = queue.pop(0)
        nu = norm_url(pu)
        if nu in seen_pages:
            continue
        seen_pages.add(nu)
        pages_fetched += 1
        res = http_get(pu, max_bytes=MAX_HTML_BYTES, timeout=15, retries=0)
        if res.get("error") or res.get("status", 0) != 200:
            continue
        text = decode_body(res.get("body", b""), res.get("content_type", ""))
        if not looks_like_html(res.get("body", b""), res.get("content_type", "")):
            continue
        pr = parse_html_features(text)
        page_url = res.get("url") or pu
        found = collect_from_page(pr, page_url)
        if found:
            for pl in _pagination_links(pr, page_url):
                npl = norm_url(pl)
                if npl not in seen_pages and npl not in seen_probe and same_site(pl, home_url):
                    seen_probe.add(npl)
                    queue.append(pl)
        if len(articles) >= max_articles * 3:
            break

    if articles:
        mode = "feed 链接形状" if has_anchor else "通用列表页"
        print(f"[info] 归档/列表页遍历（{mode}）收集到 {len(articles)} 个候选文章链接")
    return list(articles.values())


def discover_all_articles(url: str, max_articles: int, summary_limit: int):
    url = (url or "").strip()
    res = http_get(url, max_bytes=MAX_HTML_BYTES, timeout=20, retries=0)
    if res.get("error"):
        raise ValueError(f"无法访问 {url}：{res['error']}")
    if res.get("status", 0) >= 400:
        raise ValueError(f"{url} 返回 HTTP {res['status']}")

    final_url = res.get("url") or url
    body = res.get("body", b"")
    ctype = res.get("content_type", "")
    parser = None
    home_parser = None
    home_url = final_url
    feed_articles = []
    feed_url = ""

    parsed0 = feedparser.parse(body)
    is_feed_input = bool(parsed0.entries) and not looks_like_html(body, ctype)

    if is_feed_input:
        feed_url = final_url
        entries = fetch_feed_pages(final_url, parsed0)
        feed_articles = articles_from_feed_entries(entries, summary_limit)
        print(f"[info] 输入地址是 feed：读取到 {len(feed_articles)} 条")
    else:
        text = decode_body(body, ctype)
        parser = parse_html_features(text)
        # 1) WordPress REST：一次拿全所有文章
        wp = discover_wordpress(final_url, text, res.get("headers", {}), max_articles, summary_limit)
        if wp:
            return wp, "wordpress"
        # 2) RSS / Atom
        feed_url, entries = find_feed_from_page(final_url, parser)
        if feed_url:
            feed_articles = articles_from_feed_entries(entries, summary_limit)
            print(f"[info] 自动发现 feed：{feed_url}（{len(feed_articles)} 条）")
        else:
            print("[info] 未发现 RSS/Atom，改用站点地图 / 归档页自动发现")
        home_parser = parser
        home_url = final_url

    # 3) sitemap（支持索引递归）
    sitemap_items = discover_sitemap_urls(url, final_url, parser)
    sitemap_candidates = choose_sitemap_candidates(feed_articles, sitemap_items, max_articles)
    if sitemap_candidates:
        print(f"[info] sitemap 匹配出 {len(sitemap_candidates)} 篇需要补抓的文章")

    # 4) 没有匹配到补抓项时，从首页/归档页按 feed 链接形状找更多文章
    archive_candidates = []
    if not sitemap_candidates:
        if home_parser is None:
            # 输入是 feed：尝试打开 feed 所在站点的首页
            cand_home = homepage_from_feed_url(feed_url or final_url)
            r = http_get(cand_home, max_bytes=MAX_HTML_BYTES, timeout=15, retries=0)
            if not r.get("error") and r.get("status", 0) == 200 and looks_like_html(r.get("body", b""), r.get("content_type", "")):
                home_parser = parse_html_features(decode_body(r.get("body", b""), r.get("content_type", "")))
                home_url = r.get("url") or cand_home
        if home_parser is not None:
            archive_candidates = crawl_archive_candidates(home_parser, home_url, feed_articles, max_articles)

    # 合并补抓候选（sitemap 优先，归档补充），去重并排除 feed 已有
    ordered = []
    seen_cand = set()
    feed_norms = {norm_url(a["url"]) for a in feed_articles}
    for cand in list(sitemap_candidates) + list(archive_candidates):
        nu = norm_url(cand[0])
        if nu in seen_cand or nu in feed_norms:
            continue
        seen_cand.add(nu)
        ordered.append(cand)

    remaining = max(0, max_articles - len(feed_articles))
    extra_articles = fetch_articles_from_candidates(ordered, summary_limit, remaining)

    # 兜底：没有 feed 也没从 sitemap 抓到东西时，用通用归档页遍历再试一次
    if not feed_articles and not extra_articles:
        if home_parser is None:
            cand_home = homepage_from_feed_url(feed_url or final_url)
            r = http_get(cand_home, max_bytes=MAX_HTML_BYTES, timeout=15, retries=0)
            if not r.get("error") and r.get("status", 0) == 200:
                home_parser = parse_html_features(decode_body(r.get("body", b""), r.get("content_type", "")))
                home_url = r.get("url") or cand_home
        if home_parser is not None:
            generic = crawl_archive_candidates(home_parser, home_url, [], max_articles)
            extra_articles = fetch_articles_from_candidates(generic, summary_limit, max_articles)

    # 合并 + 按 URL 去重 + 按发布时间倒序
    merged = []
    seen = set()
    for art in list(feed_articles) + list(extra_articles):
        nu = norm_url(art.get("url", ""))
        if not nu or nu in seen:
            continue
        seen.add(nu)
        merged.append(art)
    merged.sort(key=lambda a: a.get("published") or 0, reverse=True)
    if len(merged) > max_articles:
        merged = merged[:max_articles]
    mode_parts = []
    if feed_articles:
        mode_parts.append("feed")
    if sitemap_candidates:
        mode_parts.append("sitemap")
    if archive_candidates:
        mode_parts.append("archive")
    if not mode_parts and extra_articles:
        mode_parts.append("site")
    mode = "+".join(mode_parts) or "unknown"
    return merged, mode


def backfill_source(config: dict, source_name: str, source_url: str,
                    category: str, max_articles: int = MAX_BACKFILL_ARTICLES) -> None:
    sources = config.get("sources") or []
    src = None
    for s in sources:
        if source_name and s.get("name") == source_name:
            src = s
            break
    if src is None and source_url:
        for s in sources:
            if s.get("url") == source_url:
                src = s
                break
    if src is None:
        raise ValueError(f"来源「{source_name or source_url}」不在 sources.json 中，请先在后台保存订阅源")
    name = src.get("name") or source_name
    url = src.get("url") or source_url
    cat = src.get("category") or category or "资讯"
    summary_limit = int((config.get("site") or {}).get("summary_limit", SUMMARY_LIMIT) or SUMMARY_LIMIT)
    max_articles = max(1, min(int(max_articles or MAX_BACKFILL_ARTICLES), MAX_BACKFILL_ARTICLES))

    print(f"[info] 全量抓取开始：{name} -> {url}（规则：自动适配，最多 {max_articles} 篇）")
    articles, mode = discover_all_articles(url, max_articles, summary_limit)
    if not articles:
        raise ValueError("没有发现任何文章：该站点可能没有公开的 RSS / sitemap / 归档页，或站点阻止了抓取")
    print(f"[info] 自动适配方式：{mode}，共发现 {len(articles)} 篇文章")

    now_dt = now_cst()
    now_ts = int(now_dt.timestamp())
    run_date = now_dt.strftime("%Y-%m-%d")

    days = {}
    existing = {}
    if DATA_DIR.exists():
        for path in sorted(DATA_DIR.glob("????-??-??.json")):
            day = load_json(path, None)
            if not day or not isinstance(day.get("items"), list):
                continue
            d = day.get("date") or path.stem
            day["date"] = d
            days[d] = day
            for it in day["items"]:
                nu = norm_url(it.get("url", ""))
                if nu:
                    existing[nu] = (d, it)

    added = updated = skipped = 0
    changed_days = set()
    for art in articles:
        link = art.get("url") or ""
        nu = norm_url(link)
        if not nu:
            continue
        if nu in existing:
            d, it = existing[nu]
            new_summary = art.get("summary") or ""
            changed = False
            if new_summary and len(new_summary) > len(it.get("summary") or ""):
                it["summary"] = new_summary
                changed = True
            if changed:
                updated += 1
                changed_days.add(d)
            else:
                skipped += 1
            continue

        pub = int(art.get("published") or 0)
        if pub > now_ts + 86400:
            pub = now_ts
        if pub < 315532800:  # 1980 年以前视为无效日期，归到抓取当天
            pub = now_ts
        day_date = datetime.fromtimestamp(pub, CST).strftime("%Y-%m-%d")
        if day_date not in days:
            days[day_date] = {"date": day_date, "items": []}
        item = {
            "title": art.get("title") or "（无标题）",
            "url": link,
            "source": name,
            "category": cat,
            "summary": art.get("summary") or "",
            "published": pub,
            "also": [],
        }
        days[day_date]["items"].append(item)
        existing[nu] = (day_date, item)
        changed_days.add(day_date)
        added += 1

    for d in sorted(changed_days):
        day = days[d]
        day["items"].sort(key=lambda it: it.get("published", 0), reverse=True)
        day["generated_at"] = now_dt.isoformat(timespec="seconds")
        save_json(DATA_DIR / f"{d}.json", day)

    # 把已全量抓取到的 URL 记入 seen，避免当天日更重复抓入
    seen = load_json(SEEN_FILE, {"urls": {}, "titles": []})
    seen_urls = seen.setdefault("urls", {})
    for art in articles:
        nu = norm_url(art.get("url") or "")
        if nu:
            seen_urls[nu] = now_ts
    cutoff = now_ts - SEEN_DAYS * 86400
    seen["urls"] = {k: v for k, v in seen_urls.items() if v >= cutoff}
    seen["titles"] = [t for t in seen.get("titles", []) if t.get("ts", 0) >= cutoff]
    save_json(SEEN_FILE, seen)

    render_site(config)
    print(
        f"[ok] 全量抓取完成：发现 {len(articles)} 篇；新增 {added} 篇，"
        f"更新摘要 {updated} 篇，已存在跳过 {skipped} 篇，影响 {len(changed_days)} 个日期"
    )


# --------------------------------------------------------------------------
# 渲染
# --------------------------------------------------------------------------

def load_days() -> list:
    days = []
    if DATA_DIR.exists():
        for path in sorted(DATA_DIR.glob("????-??-??.json")):
            day = load_json(path, None)
            if day and isinstance(day.get("items"), list):
                days.append(day)
    days.sort(key=lambda d: d["date"], reverse=True)
    return days


def fmt_date_cn(date_str: str) -> str:
    d = datetime.strptime(date_str, "%Y-%m-%d")
    return f"{d.year}年{d.month}月{d.day}日 {WEEKDAYS[d.weekday()]}"


def source_slug(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:40]
    digest = hashlib.sha1((name or "").encode("utf-8")).hexdigest()[:8]
    return f"{base}-{digest}" if base else f"src-{digest}"


def render_item(it: dict, day_date: str, full_time: bool = False) -> str:
    dt = datetime.fromtimestamp(it["published"], CST)
    if full_time:
        time_str = dt.strftime("%Y-%m-%d %H:%M")
    else:
        time_str = dt.strftime("%H:%M") if dt.strftime("%Y-%m-%d") == day_date else dt.strftime("%m-%d %H:%M")
    also = [s for s in it.get("also", []) if s and s != it["source"]]
    also_html = f'        <p class="item-also">其他来源：{esc("、".join(also))}</p>' if also else ""
    summary_html = f'        <p class="item-summary">{esc(it["summary"])}</p>' if it.get("summary") else ""
    cat = it.get("category", "")
    cat_html = f'<span class="chip chip-cat">{esc(cat)}</span>' if cat else ""
    item_date = day_date or dt.strftime("%Y-%m-%d")
    return f"""      <article class="item" data-url="{esc(it["url"])}" data-title="{esc(it["title"])}" data-source="{esc(it["source"])}" data-category="{esc(cat)}" data-summary="{esc(it.get("summary", ""))}" data-published="{int(it.get("published") or 0)}" data-date="{esc(item_date)}" data-also="{esc("、".join(also))}">
        <div class="item-meta">
          <span class="unread-dot" aria-label="未读"></span>
          <span class="chip">{esc(it["source"])}</span>{cat_html}
          <time class="item-time" datetime="{esc(dt.isoformat())}">{esc(time_str)}</time>
        </div>
        <h2 class="item-title"><a href="{esc(it["url"])}" target="_blank" rel="noopener noreferrer nofollow">{esc(it["title"])}</a></h2>
{summary_html}
{also_html}
        <div class="item-actions" role="group" aria-label="阅读操作">
          <button type="button" class="item-act" data-act="later" aria-pressed="false">稍后读</button>
          <button type="button" class="item-act" data-act="fav" aria-pressed="false">收藏</button>
          <button type="button" class="item-act" data-act="read" aria-pressed="false">标为已读</button>
        </div>
      </article>"""


def render_sidebar(config, day, all_days, root: str, current_date: str, active_source: str = "") -> str:
    counts = {}
    for it in day.get("items", []):
        counts[it["source"]] = counts.get(it["source"], 0) + 1

    rows = []
    for src in config["sources"]:
        name = src["name"]
        c = counts.get(name, 0)
        cls = "feed-row has-items" if c else "feed-row"
        active_cls = " active" if name == active_source else ""
        aria_current = ' aria-current="page"' if name == active_source else ""
        rows.append(
            f'        <li class="{cls}{active_cls}"><a class="feed-link" href="{root}source/{source_slug(name)}/"{aria_current}>'
            f'<span class="feed-dot"></span>'
            f'<span class="feed-name">{esc(name)}</span>'
            f'<span class="feed-count">{c}</span></a></li>'
        )
    feeds_html = "\n".join(rows)

    arch = []
    for d in all_days[:MAX_DAYS_SHOWN]:
        ds = d["date"]
        wd = WEEKDAYS[datetime.strptime(ds, "%Y-%m-%d").weekday()]
        active = ' class="active"' if ds == current_date else ""
        arch.append(
            f'        <li><a{active} href="{root}d/{ds}/"><span>{ds}</span>'
            f'<span class="archive-weekday">{wd}</span></a></li>'
        )
    arch_html = "\n".join(arch) or '        <li><span class="feed-name">暂无归档</span></li>'

    return f"""    <div class="side-block">
      <h2 class="side-title">订阅源</h2>
      <ul class="feed-list">
{feeds_html}
      </ul>
    </div>
    <div class="side-block" id="archive">
      <h2 class="side-title">归档</h2>
      <ul class="archive-list">
{arch_html}
      </ul>
      <p class="archive-more"><a href="{root}archive/">查看全部归档 →</a></p>
      <p class="side-note">个人 RSS 阅读器，只保留标题、短摘要和原文链接。</p>
    </div>"""


def write_feed(config, days) -> None:
    base = (config.get("site", {}).get("base_url") or "").rstrip("/")
    if not base:
        return
    site = config.get("site", {})
    entries = []
    for day in days[:14]:
        for it in day.get("items", []):
            dt = datetime.fromtimestamp(it["published"], CST)
            entries.append(f"""    <item>
      <title>{esc(it["title"])}</title>
      <link>{esc(it["url"])}</link>
      <guid isPermaLink="true">{esc(it["url"])}</guid>
      <pubDate>{dt.strftime("%a, %d %b %Y %H:%M:%S %z")}</pubDate>
      <description>{esc(it.get("summary", ""))}</description>
    </item>""")
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>{esc(site.get("title", "RSS 读报"))}</title>
    <link>{esc(base)}/</link>
    <description>{esc(site.get("subtitle", ""))}</description>
    <language>zh-cn</language>
{chr(10).join(entries)}
  </channel>
</rss>
"""
    (DOCS / "feed.xml").write_text(xml, encoding="utf-8")


def ensure_source_health(config) -> None:
    """没有跑过抓取时也保证后台能读到一份来源健康数据（标记为 untested）。"""
    health = load_json(HEALTH_FILE, {})
    if not isinstance(health, dict):
        health = {}
    old_sources = health.get("sources") if isinstance(health.get("sources"), dict) else {}
    new_sources = {}
    changed = not HEALTH_FILE.exists()
    now_iso = now_cst().isoformat(timespec="seconds")
    for src in config.get("sources", []):
        name = src.get("name", "")
        url = src.get("url", "")
        category = src.get("category") or "资讯"
        entry = old_sources.get(name)
        if not isinstance(entry, dict):
            entry = {
                "name": name,
                "url": url,
                "category": category,
                "status": "untested",
                "error": "",
                "last_attempt_at": "",
                "last_success_at": "",
                "duration_ms": 0,
                "entries": 0,
                "new_items": 0,
                "consecutive_failures": 0,
                "history": [],
            }
            changed = True
        elif entry.get("url") != url or (entry.get("category") or "资讯") != category:
            entry = dict(entry)
            entry["url"] = url
            entry["category"] = category
            changed = True
        new_sources[name] = entry
    if list(old_sources.keys()) != list(new_sources.keys()):
        changed = True
    if changed:
        health["generated_at"] = health.get("generated_at") or now_iso
        health["sources"] = new_sources
        save_json(HEALTH_FILE, health)


def build_search_index(days: list) -> str:
    """生成按五年分片的纯静态搜索索引，返回版本号（写到 docs/search/）。"""
    search_root = DOCS / "search"
    if search_root.exists():
        shutil.rmtree(search_root)
    search_root.mkdir(parents=True, exist_ok=True)

    parts: dict[str, list] = {}
    total = 0
    for day in days:
        d = day.get("date", "")
        if not d:
            continue
        try:
            year = int(d[:4])
            start = (year // 5) * 5
            bucket = f"{start}-{start + 4}"
        except ValueError:
            bucket = d[:4] or "unknown"
        for it in day.get("items", []):
            url = it.get("url") or ""
            if not url:
                continue
            also = [s for s in it.get("also", []) if s and s != it.get("source")]
            parts.setdefault(bucket, []).append({
                "u": url,
                "t": it.get("title") or "",
                "s": it.get("summary") or "",
                "src": it.get("source") or "",
                "c": it.get("category") or "",
                "d": d,
                "ts": int(it.get("published") or 0),
                "a": also,
            })
            total += 1

    manifest_parts = []
    for bucket in sorted(parts.keys(), reverse=True):
        rows = parts[bucket]
        rows.sort(key=lambda x: (x["ts"], x["d"]), reverse=True)
        filename = f"{bucket}.json"
        (search_root / filename).write_text(
            json.dumps(rows, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        manifest_parts.append({"id": bucket, "file": filename, "count": len(rows)})

    version = hashlib.sha256(
        json.dumps(manifest_parts, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:10]
    manifest = {
        "generated_at": now_cst().isoformat(timespec="seconds"),
        "total": total,
        "version": version,
        "parts": manifest_parts,
    }
    (search_root / "index.json").write_text(
        json.dumps(manifest, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return version


def build_category_tabs(config, days: list) -> str:
    """生成分类筛选按钮：来源配置里的分类优先，其余历史分类补在后面。"""
    categories = []

    def add(value) -> None:
        name = (value or "").strip()
        if name and name not in categories:
            categories.append(name)

    for src in config.get("sources", []):
        add(src.get("category") or "资讯")
    for day in reversed(days):
        for it in day.get("items", []):
            add(it.get("category"))

    tabs = [
        '<button type="button" class="category-tab is-active" data-category="" '
        'aria-pressed="true">全部</button>'
    ]
    for name in categories:
        tabs.append(
            f'<button type="button" class="category-tab" data-category="{esc(name)}" '
            f'aria-pressed="false">{esc(name)}</button>'
        )
    return "".join(tabs)


def render_site(config) -> None:
    page_tpl = (TEMPLATES / "page.html").read_text(encoding="utf-8")
    style = (TEMPLATES / "style.css").read_text(encoding="utf-8")
    style_ver = hashlib.sha256(style.encode("utf-8")).hexdigest()[:10]
    reader_js = (TEMPLATES / "reader.js").read_text(encoding="utf-8")
    app_ver = hashlib.sha256(reader_js.encode("utf-8")).hexdigest()[:10]

    (DOCS / "static").mkdir(parents=True, exist_ok=True)
    (DOCS / "static" / "style.css").write_text(style, encoding="utf-8")
    (DOCS / "static" / "reader.js").write_text(reader_js, encoding="utf-8")
    (DOCS / ".nojekyll").write_text("", encoding="utf-8")

    # 简单的订阅源管理后台（纯静态页，不链接在公开页面里，noindex）
    admin_src = TEMPLATES / "admin.html"
    if admin_src.exists():
        (DOCS / "admin").mkdir(parents=True, exist_ok=True)
        (DOCS / "admin" / "index.html").write_text(admin_src.read_text(encoding="utf-8"), encoding="utf-8")

    site_cfg = config.get("site", {})

    # 自定义域名（GitHub Pages 读取 docs/CNAME）
    cname = (site_cfg.get("cname") or "").strip()
    if cname:
        (DOCS / "CNAME").write_text(cname + "\n", encoding="utf-8")

    # 友好 404 页：按站点根路径生成绝对链接（自定义域名是 /，github.io 项目页是 /rss-reader/）
    tpl404 = TEMPLATES / "404.html"
    if tpl404.exists():
        base_path = "/"
        if site_cfg.get("base_url"):
            bp = urlsplit(site_cfg["base_url"]).path.rstrip("/")
            base_path = bp + "/" if bp else "/"
        (DOCS / "404.html").write_text(
            tpl404.read_text(encoding="utf-8").replace("{{BASE}}", base_path), encoding="utf-8"
        )

    days = load_days()
    ensure_source_health(config)
    search_ver = build_search_index(days)
    category_tabs = build_category_tabs(config, days)
    site = config.get("site", {})
    site_title = site.get("title", "RSS 读报")
    site_sub = site.get("subtitle", "每日科技新闻 · 自动抓取去重")
    has_feed = bool((site.get("base_url") or "").strip())
    today = now_cst().strftime("%Y-%m-%d")
    page_size = max(1, int(site.get("page_size", 20) or 20))
    sidebar_day = days[0] if days else {"date": today, "items": []}

    def day_page_url(day_date: str, page: int, root: str, is_index: bool = False) -> str:
        """某天第 page 页的链接：第 1 页是日期目录，第 2 页起是 d/<date>/p<k>/。"""
        if page <= 1:
            return f"{root}index.html" if is_index else f"{root}d/{day_date}/"
        return f"{root}d/{day_date}/p{page}/"

    def render_pager_html(page: int, total: int, first_url: str, pattern: str) -> str:
        if total <= 1:
            return ""
        if page > 1:
            prev_html = (
                f'<a class="pg-btn" href="' + (first_url if page - 1 == 1 else pattern.replace("{n}", str(page - 1))) + '" '
                f'rel="prev" aria-label="上一页"><span class="pg-arrow" aria-hidden="true">‹</span>上一页</a>'
            )
        else:
            prev_html = (
                '<span class="pg-btn disabled" aria-disabled="true">'
                '<span class="pg-arrow" aria-hidden="true">‹</span>上一页</span>'
            )

        # 页码窗口：首页、末页、当前页 ±1，中间用省略号
        nums = sorted({1, total, page - 1, page, page + 1} & set(range(1, total + 1)))
        nums_html = []
        last = 0
        for n in nums:
            if last and n - last > 1:
                nums_html.append('<span class="pg-ellipsis" aria-hidden="true">…</span>')
            if n == page:
                nums_html.append(f'<span class="pg-num cur" aria-current="page">{n}</span>')
            else:
                href = first_url if n == 1 else pattern.replace("{n}", str(n))
                nums_html.append(
                    f'<a class="pg-num" href="{href}" aria-label="第 {n} 页">{n}</a>'
                )
            last = n

        if page < total:
            next_url = pattern.replace("{n}", str(page + 1))
            next_html = (
                f'<a class="pg-btn" href="{next_url}" '
                f'rel="next" aria-label="下一页">下一页<span class="pg-arrow" aria-hidden="true">›</span></a>'
            )
        else:
            next_html = (
                '<span class="pg-btn disabled" aria-disabled="true">'
                '下一页<span class="pg-arrow" aria-hidden="true">›</span></span>'
            )

        js = """<script>
(function () {
  var form = document.querySelector(".pager-jump");
  if (!form) return;
  form.addEventListener("submit", function (e) {
    e.preventDefault();
    var total = parseInt(form.getAttribute("data-total"), 10) || 1;
    var input = form.querySelector("input");
    var n = parseInt(input.value, 10);
    if (isNaN(n)) { input.focus(); return; }
    n = Math.min(Math.max(1, n), total);
    var target = n === 1 ? form.getAttribute("data-url-first")
      : form.getAttribute("data-url-pattern").replace("{n}", String(n));
    window.location.href = target;
  });
})();
</script>"""

        return (
            '    <nav class="pager" aria-label="分页导航">\n'
            '      <div class="pager-pages">\n'
            f'        {prev_html}\n'
            f'        <span class="pager-nums">{"".join(nums_html)}</span>\n'
            f'        {next_html}\n'
            '      </div>\n'
            f'      <form class="pager-jump" data-total="{total}" data-url-first="{first_url}" data-url-pattern="{pattern}">\n'
            '        <label for="pg-input">前往第</label>\n'
            f'        <input id="pg-input" type="number" inputmode="numeric" min="1" max="{total}" step="1" placeholder="页码" aria-label="输入页码">\n'
            f'        <span class="pg-total">页 / 共 {total} 页</span>\n'
            '        <button type="submit">跳转</button>\n'
            '      </form>\n'
            '    </nav>\n'
            + js
        )

    def render_pager(day_date: str, page: int, total: int, root: str, is_index: bool) -> str:
        first_url = day_page_url(day_date, 1, root, is_index)
        pattern = f"{root}d/{day_date}/p{{n}}/"
        return render_pager_html(page, total, first_url, pattern)

    def build_page(day: dict, root: str, is_index: bool, page: int = 1) -> str:
        all_items = day.get("items", [])
        d = day["date"]
        total_pages = max(1, (len(all_items) + page_size - 1) // page_size)
        page = min(max(1, page), total_pages)
        start = (page - 1) * page_size
        items = all_items[start:start + page_size]

        if is_index and d == today:
            heading = "今日更新"
        elif is_index:
            heading = "最新更新"
        else:
            heading = fmt_date_cn(d)

        updated = ""
        if day.get("generated_at"):
            try:
                updated = datetime.fromisoformat(day["generated_at"]).strftime("%m-%d %H:%M")
            except Exception:
                updated = ""

        sub_parts = [f"共 {len(all_items)} 条", f"订阅 {len(config['sources'])} 个源"]
        if total_pages > 1:
            sub_parts.append(f"第 {page} / {total_pages} 页")
        if updated:
            sub_parts.append(f"更新于 {updated}")

        if items:
            items_html = "\n".join(render_item(it, d) for it in items)
        else:
            items_html = '      <p class="empty">今天还没有抓到新内容，稍后再来看看。</p>'
        pager_html = render_pager(d, page, total_pages, root, is_index)

        feed_link = f'<a class="top-link" href="{root}feed.xml">RSS 订阅</a>' if has_feed else ""
        feed_alternate = (
            f'<link rel="alternate" type="application/rss+xml" title="{esc(site_title)}" href="{root}feed.xml">'
            if has_feed else ""
        )

        title_text = f"{heading} · {site_title}" if not is_index else f"{site_title} · {site_sub}"
        if page > 1:
            title_text = f"第 {page} 页 · {title_text}"

        out = page_tpl
        repl = {
            "TITLE": esc(title_text),
            "SITE_TITLE": esc(site_title),
            "SITE_SUBTITLE": esc(site_sub),
            "ROOT": root,
            "STYLE_VER": style_ver,
            "APP_VER": app_ver,
            "SEARCH_VER": search_ver,
            "CATEGORY_TABS": category_tabs,
            "PAGE_HEADING": esc(heading),
            "PAGE_SUB": esc(" · ".join(sub_parts)),
            "SIDEBAR": render_sidebar(config, day, days, root, d),
            "ITEMS": items_html,
            "PAGER": pager_html,
            "FEED_LINK": feed_link,
            "FEED_ALTERNATE": feed_alternate,
            "TODAY_LABEL": esc(today),
            "FOOTER": esc(
                "本站是一个个人 RSS 阅读器，仅展示标题、短摘要片段与原文链接，"
                "文章版权归原作者及原媒体所有。 · 由 GitHub Actions 每日自动更新"
            ),
        }
        for k, v in repl.items():
            out = out.replace("{{" + k + "}}", v)
        return out

    for day in days:
        d = day["date"]
        total_pages = max(1, (len(day.get("items", [])) + page_size - 1) // page_size)

        out_dir = DIGEST_DIR / d
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "index.html").write_text(
            build_page(day, "../../", is_index=False, page=1), encoding="utf-8"
        )

        # 第 2 页起：docs/d/<date>/p<k>/index.html
        for page in range(2, total_pages + 1):
            pdir = out_dir / f"p{page}"
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "index.html").write_text(
                build_page(day, "../../../", is_index=False, page=page), encoding="utf-8"
            )

        # 清理多余的旧分页目录（条目数变少时）
        for stale in out_dir.glob("p*"):
            if stale.is_dir() and stale.name[1:].isdigit() and int(stale.name[1:]) > total_pages:
                for f in stale.glob("*"):
                    f.unlink()
                stale.rmdir()

    # 全部归档页：让全量回填进去的旧文章也能从侧栏入口一路点到
    archive_dir = DOCS / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    total_items = sum(len(d.get("items", [])) for d in days)
    by_year = {}
    for d in days:
        ds = d["date"]
        by_year.setdefault(ds[:4], []).append(d)
    archive_blocks = []
    for year in sorted(by_year.keys(), reverse=True):
        rows = []
        for d in by_year[year]:
            ds = d["date"]
            wd = WEEKDAYS[datetime.strptime(ds, "%Y-%m-%d").weekday()]
            cnt = len(d.get("items", []))
            rows.append(
                f'          <li><a href="../d/{esc(ds)}/"><span>{esc(ds)}</span>'
                f'<span class="archive-weekday">{wd}</span>'
                f'<span class="archive-count">{cnt} 条</span></a></li>'
            )
        archive_blocks.append(
            f'        <section class="archive-year">\n'
            f'          <h2>{esc(year)}</h2>\n'
            f'          <ul class="archive-all-list">\n{chr(10).join(rows)}\n          </ul>\n'
            f'        </section>'
        )
    if not archive_blocks:
        archive_items = '      <p class="empty">暂无归档。</p>'
    else:
        archive_items = '    <div class="archive-page">\n' + "\n".join(archive_blocks) + "\n    </div>"
    archive_feed_link = '<a class="top-link" href="../feed.xml">RSS 订阅</a>' if has_feed else ""
    archive_feed_alternate = (
        f'<link rel="alternate" type="application/rss+xml" title="{esc(site_title)}" href="../feed.xml">'
        if has_feed else ""
    )
    archive_out = page_tpl
    archive_repl = {
        "TITLE": esc(f"全部归档 · {site_title}"),
        "SITE_TITLE": esc(site_title),
        "SITE_SUBTITLE": esc(site_sub),
        "ROOT": "../",
        "STYLE_VER": style_ver,
        "APP_VER": app_ver,
        "SEARCH_VER": search_ver,
        "CATEGORY_TABS": category_tabs,
        "PAGE_HEADING": "全部归档",
        "PAGE_SUB": esc(f"共 {len(days)} 天 · {total_items} 条"),
        "SIDEBAR": render_sidebar(config, sidebar_day, days, "../", ""),
        "ITEMS": archive_items,
        "PAGER": "",
        "FEED_LINK": archive_feed_link,
        "FEED_ALTERNATE": archive_feed_alternate,
        "TODAY_LABEL": esc(today),
        "FOOTER": esc(
            "本站是一个个人 RSS 阅读器，仅展示标题、短摘要片段与原文链接，"
            "文章版权归原作者及原媒体所有。 · 由 GitHub Actions 每日自动更新"
        ),
    }
    for k, v in archive_repl.items():
        archive_out = archive_out.replace("{{" + k + "}}", v)
    (archive_dir / "index.html").write_text(archive_out, encoding="utf-8")

    # 每个订阅源的详情页：/source/<slug>/，支持分页与跳页
    source_root = DOCS / "source"
    if source_root.exists():
        shutil.rmtree(source_root)
    source_root.mkdir(parents=True, exist_ok=True)
    items_by_source = {src["name"]: [] for src in config["sources"]}
    for day in days:
        for it in day.get("items", []):
            nm = it.get("source")
            if nm in items_by_source:
                items_by_source[nm].append((day["date"], it))

    for src in config["sources"]:
        name = src["name"]
        slug = source_slug(name)
        src_items = sorted(
            items_by_source.get(name, []),
            key=lambda pair: (int(pair[1].get("published") or 0), pair[0]),
            reverse=True,
        )
        total = len(src_items)
        total_pages = max(1, (total + page_size - 1) // page_size)
        sdir = source_root / slug
        category = (src.get("category") or "").strip()
        for page in range(1, total_pages + 1):
            start = (page - 1) * page_size
            page_items = [it for _, it in src_items[start:start + page_size]]
            page_root = "../../" if page == 1 else "../../../"
            if page_items:
                src_items_html = "\n".join(render_item(it, "", full_time=True) for it in page_items)
            else:
                src_items_html = '      <p class="empty">这个订阅源还没有抓到内容。</p>'

            sub_parts = [f"共 {total} 条"]
            if category:
                sub_parts.append(f"分类：{category}")
            if total_pages > 1:
                sub_parts.append(f"第 {page} / {total_pages} 页")
            first_url = f"{page_root}source/{slug}/"
            pat = f"{page_root}source/{slug}/p{{n}}/"
            src_feed_link = f'<a class="top-link" href="{page_root}feed.xml">RSS 订阅</a>' if has_feed else ""
            src_feed_alt = (
                f'<link rel="alternate" type="application/rss+xml" title="{esc(site_title)}" href="{page_root}feed.xml">'
                if has_feed else ""
            )
            page_title = f"{name} · {site_title}"
            if page > 1:
                page_title = f"第 {page} 页 · {page_title}"
            out = page_tpl
            repl = {
                "TITLE": esc(page_title),
                "SITE_TITLE": esc(site_title),
                "SITE_SUBTITLE": esc(site_sub),
                "ROOT": page_root,
                "STYLE_VER": style_ver,
                "APP_VER": app_ver,
                "SEARCH_VER": search_ver,
                "CATEGORY_TABS": category_tabs,
                "PAGE_HEADING": esc(name),
                "PAGE_SUB": esc(" · ".join(sub_parts)),
                "SIDEBAR": render_sidebar(config, sidebar_day, days, page_root, "", active_source=name),
                "ITEMS": src_items_html,
                "PAGER": render_pager_html(page, total_pages, first_url, pat),
                "FEED_LINK": src_feed_link,
                "FEED_ALTERNATE": src_feed_alt,
                "TODAY_LABEL": esc(today),
                "FOOTER": esc(
                    "本站是一个个人 RSS 阅读器，仅展示标题、短摘要片段与原文链接，"
                    "文章版权归原作者及原媒体所有。 · 由 GitHub Actions 每日自动更新"
                ),
            }
            for k, v in repl.items():
                out = out.replace("{{" + k + "}}", v)
            pdir = sdir if page == 1 else sdir / f"p{page}"
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "index.html").write_text(out, encoding="utf-8")

    if days:
        (DOCS / "index.html").write_text(build_page(days[0], "", is_index=True, page=1), encoding="utf-8")
    else:
        empty_day = {"date": today, "items": [], "generated_at": ""}
        (DOCS / "index.html").write_text(build_page(empty_day, "", is_index=True, page=1), encoding="utf-8")

    if has_feed:
        write_feed(config, days)


# --------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Daily RSS reader")
    parser.add_argument("--render-only", action="store_true", help="不抓取，仅按 docs/data 重新渲染页面")
    parser.add_argument("--backfill-source", default="", help="全量抓取：sources.json 中的来源名")
    parser.add_argument("--backfill-url", default="", help="全量抓取：来源地址（RSS 或博客首页，自动适配）")
    parser.add_argument("--category", default="", help="全量抓取：分类（可选，默认取 sources.json）")
    parser.add_argument("--max-articles", type=int, default=MAX_BACKFILL_ARTICLES,
                        help=f"全量抓取最多收录文章数（默认 {MAX_BACKFILL_ARTICLES}）")
    args = parser.parse_args()

    config = load_json(SOURCES_FILE, None)
    if not config or not config.get("sources"):
        print("sources.json 缺失或没有配置 sources", file=sys.stderr)
        sys.exit(1)

    if args.backfill_source or args.backfill_url:
        try:
            backfill_source(
                config, args.backfill_source.strip(), args.backfill_url.strip(),
                args.category.strip(), args.max_articles,
            )
        except Exception as exc:
            print(f"[error] 全量抓取失败: {exc}", file=sys.stderr)
            sys.exit(1)
        return

    now = now_cst()
    day_str = now.strftime("%Y-%m-%d")
    now_ts = now.timestamp()

    if not args.render_only:
        seen = load_json(SEEN_FILE, {"urls": {}, "titles": []})
        collect(config, seen, now_ts, day_str)

        cutoff = now_ts - SEEN_DAYS * 86400
        seen["urls"] = {k: v for k, v in seen.get("urls", {}).items() if v >= cutoff}
        seen["titles"] = [t for t in seen.get("titles", []) if t.get("ts", 0) >= cutoff]
        save_json(SEEN_FILE, seen)

    render_site(config)
    print(f"done: {len(load_days())} day(s) in docs/")


if __name__ == "__main__":
    main()