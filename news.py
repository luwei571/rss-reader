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
RULES_FILE = ROOT / "rules.json"
SITE_STATS_FILE = DATA_DIR / "site-stats.json"
FEED_DIR = DOCS / "feed"
DIGEST_BRIEF_DIR = DOCS / "digest"
ARCHIVE_DIR = DOCS / "archive"
DEFAULT_ARCHIVE_KEEP_DAYS = 365

CATEGORY_SLUGS = {
    "国内科技": "domestic",
    "AI 前沿": "ai",
    "软件工具": "tools",
    "商业科技": "business",
    "资讯": "news",
    "开发者": "dev",
    "海外科技": "world",
    "经济财经": "economy",
    "个人博客": "blogs",
    "经典博客": "classic-blogs",
    "知乎": "zhihu",
}

CST = timezone(timedelta(hours=8))
WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

MAX_AGE_HOURS = 72        # 初次运行时忽略超过 72 小时的旧文章
SEEN_DAYS = 30            # seen.json 保留天数
TITLE_MEMORY_DAYS = 10    # 跨天标题查重窗口
SUMMARY_LIMIT = 260       # 摘要最多保留的字符数（可在 sources.json 的 site.summary_limit 覆盖）
MAX_DAYS_SHOWN = 10       # 侧栏归档最多显示的日期数，其余在 /archive/ 查看
MAX_FEED_BYTES = 5 * 1024 * 1024  # 单个 RSS 响应体积上限（5 MB）
MAX_HTML_BYTES = 2 * 1024 * 1024  # 单篇网页/首页响应体积上限（2 MB）
MAX_WP_JSON_BYTES = 12 * 1024 * 1024  # WordPress REST 单页响应上限
MAX_SITEMAP_BYTES = 12 * 1024 * 1024  # 单个 sitemap 响应上限
MAX_BACKFILL_ARTICLES = 3000      # 单次全量抓取最多收录的文章数（安全上限）
MAX_SITEMAP_FILES = 60            # 最多展开的 sitemap 文件数
MAX_SITEMAP_URLS = 20000          # 从 sitemap 读到的 URL 上限
BACKFILL_WORKERS = 4              # 回填时并发抓取文章的线程数
TRANSLATION_CACHE_FILE = DATA_DIR / "translation-cache.json"
TRANSLATION_GOOGLE_URL = "https://translate.googleapis.com/translate_a/single"
TRANSLATION_MYMEMORY_URL = "https://api.mymemory.translated.net/get"
TRANSLATION_TIMEOUT = 12          # 单次翻译请求超时（秒）
TRANSLATION_SUMMARY_LIMIT = 150   # 只翻译摘要前 N 个字符
TRANSLATION_CACHE_DAYS = 60       # 翻译缓存保留天数
TRANSLATION_CACHE_MAX = 8000      # 翻译缓存最多保留条数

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


def source_enabled(src: dict) -> bool:
    """sources.json 中 enabled 缺省为 true；显式 false 才停用。"""
    return src.get("enabled", True) is not False


def enabled_sources(config: dict) -> list:
    return [s for s in config.get("sources", []) if source_enabled(s)]


def archive_keep_days(config: dict) -> int:
    try:
        value = int((config.get("site") or {}).get("archive_keep_days", DEFAULT_ARCHIVE_KEEP_DAYS))
    except (TypeError, ValueError):
        value = DEFAULT_ARCHIVE_KEEP_DAYS
    return max(30, min(3650, value))


def archive_cutoff(config: dict) -> str:
    """早于该日期的日报不再生成逐日 HTML，改为并入年度归档页。"""
    return (now_cst().date() - timedelta(days=archive_keep_days(config))).strftime("%Y-%m-%d")


def day_page_href(date_str: str, root: str, cutoff: str) -> str:
    if date_str >= cutoff:
        return f"{root}d/{date_str}/"
    return f"{root}archive/{date_str[:4]}/#day-{date_str}"


def category_slug(category: str) -> str:
    name = (category or "").strip()
    if name in CATEGORY_SLUGS:
        return CATEGORY_SLUGS[name]
    ascii_part = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if ascii_part:
        return ascii_part[:32]
    return "cat-" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]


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


def clean_title(raw: str) -> str:
    """清理 RSS 标题里偶发的 CDATA 包装/HTML 标签，避免原文标签直接显示。"""
    text = str(raw or "").strip()
    for _ in range(2):
        m = re.match(r"^<!\[CDATA\[(.*?)\]\]>$", text, flags=re.S)
        if not m:
            break
        text = m.group(1).strip()
    text = re.sub(r"<!\[CDATA\[|\]\]>", "", text).strip()
    return html_to_text(text) or html.unescape(text).strip()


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


# --------------------------------------------------------------------------
# 英文条目免费翻译（免 Key 公共端点；失败一律回退英文原文）
# --------------------------------------------------------------------------

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
LATIN_RE = re.compile(r"[A-Za-z]")


def translation_settings(config: dict) -> dict:
    """读取 site.translation 配置；未配置时默认开启。"""
    site = config.get("site") if isinstance(config, dict) else {}
    raw = (site or {}).get("translation")
    if not isinstance(raw, dict):
        raw = {}
    try:
        summary_limit = int(raw.get("summary_limit", TRANSLATION_SUMMARY_LIMIT) or TRANSLATION_SUMMARY_LIMIT)
    except (TypeError, ValueError):
        summary_limit = TRANSLATION_SUMMARY_LIMIT
    summary_limit = max(40, min(300, summary_limit))
    return {
        "enabled": raw.get("enabled", True) is not False,
        "summary_limit": summary_limit,
    }


def is_english_text(text: str) -> bool:
    """判断是否英文文本：有中文则跳过，避免翻译中文/中英混排新闻。"""
    value = (text or "").strip()
    if not value:
        return False
    cjk = len(CJK_RE.findall(value))
    latin = len(LATIN_RE.findall(value))
    if cjk >= 2 or latin < 4:
        return False
    compact = re.sub(r"\s+", "", value)
    if not compact:
        return False
    return (latin / len(compact)) >= 0.45


def display_title(item: dict) -> str:
    """展示用标题：有中文译文用译文，否则用原文。"""
    return ((item or {}).get("title_zh") or (item or {}).get("title") or "").strip()


def display_summary(item: dict) -> str:
    """展示用摘要：有中文译文用译文，否则用原文。"""
    return ((item or {}).get("summary_zh") or (item or {}).get("summary") or "").strip()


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


def new_translation_state() -> dict:
    return {
        "failures": 0,
        "disabled": False,
        "new": 0,
        "cache_hits": 0,
    }


def _translation_key(text: str, target: str = "zh-CN") -> str:
    return hashlib.sha1((target + "\n" + text).encode("utf-8")).hexdigest()


def load_translation_cache() -> dict:
    raw = load_json(TRANSLATION_CACHE_FILE, {})
    entries = raw.get("entries") if isinstance(raw, dict) else {}
    clean = {}
    if isinstance(entries, dict):
        for key, value in entries.items():
            if isinstance(value, dict) and isinstance(value.get("zh"), str) and value["zh"].strip():
                clean[str(key)] = {"zh": value["zh"].strip(), "ts": int(value.get("ts") or 0)}
            elif isinstance(value, str) and value.strip():
                clean[str(key)] = {"zh": value.strip(), "ts": 0}
    return {"version": 1, "entries": clean}


def save_translation_cache(cache: dict) -> None:
    """紧凑写入翻译缓存，并按时间/数量裁剪，避免长期膨胀。"""
    entries = cache.get("entries") if isinstance(cache, dict) else None
    if not isinstance(entries, dict):
        entries = {}
    now_ts = int(time.time())
    cutoff = now_ts - TRANSLATION_CACHE_DAYS * 86400
    kept = [
        (key, value) for key, value in entries.items()
        if isinstance(value, dict) and value.get("zh") and int(value.get("ts") or 0) >= cutoff
    ]
    if len(kept) > TRANSLATION_CACHE_MAX:
        kept.sort(key=lambda pair: int(pair[1].get("ts") or 0), reverse=True)
        kept = kept[:TRANSLATION_CACHE_MAX]
    payload = {
        "version": 1,
        "updated_at": now_cst().isoformat(timespec="seconds"),
        "entries": dict(kept),
    }
    TRANSLATION_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    TRANSLATION_CACHE_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


def _translate_google_free(text: str, timeout: int = TRANSLATION_TIMEOUT) -> str:
    """Google 翻译免 Key 公共端点（gtx）。"""
    resp = requests.get(
        TRANSLATION_GOOGLE_URL,
        params={"client": "gtx", "sl": "en", "tl": "zh-CN", "dt": "t", "q": text},
        headers={"User-Agent": UA, "Accept": "application/json,text/plain,*/*"},
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list) or not data or not isinstance(data[0], list):
        return ""
    parts = []
    for segment in data[0]:
        if isinstance(segment, list) and segment and isinstance(segment[0], str):
            parts.append(segment[0])
    return "".join(parts).strip()


def _translate_mymemory_free(text: str, timeout: int = TRANSLATION_TIMEOUT) -> str:
    """MyMemory 免 Key 兜底端点（匿名有每日字符额度，失败返回空）。"""
    resp = requests.get(
        TRANSLATION_MYMEMORY_URL,
        params={"q": text, "langpair": "en|zh-CN"},
        headers={"User-Agent": UA, "Accept": "application/json"},
        timeout=timeout,
    )
    if resp.status_code != 200:
        return ""
    data = resp.json()
    out = (((data or {}).get("responseData") or {}).get("translatedText") or "").strip()
    if not out or "MYMEMORY WARNING" in out.upper():
        return ""
    return out


def translate_text_free(text: str, cache: dict, state: dict) -> str:
    """翻译一段英文；优先缓存 → Google → MyMemory，全部失败返回空字符串。"""
    value = re.sub(r"\s+", " ", (text or "")).strip()
    if not value:
        return ""
    key = _translation_key(value)
    cached = cache.setdefault("entries", {}).get(key)
    if isinstance(cached, dict) and cached.get("zh"):
        state["cache_hits"] = int(state.get("cache_hits") or 0) + 1
        return cached["zh"]
    if state.get("disabled"):
        return ""

    last_error = ""
    for label, func in (("google", _translate_google_free), ("mymemory", _translate_mymemory_free)):
        try:
            out = func(value)
            if out:
                cache["entries"][key] = {"zh": out, "ts": int(time.time())}
                state["new"] = int(state.get("new") or 0) + 1
                return out
            last_error = f"{label}: empty response"
        except Exception as exc:
            last_error = f"{label}: {exc}"

    state["failures"] = int(state.get("failures") or 0) + 1
    if state["failures"] == 1:
        print(f"[warn] 在线翻译失败，暂保留英文原文: {last_error[:160]}")
    if state["failures"] >= 2:
        state["disabled"] = True
        print("[warn] 在线翻译连续失败，本次运行停止继续翻译（页面仍正常输出英文）")
    return ""


def translate_item(item: dict, config: dict, cache: dict, state: dict) -> bool:
    """为单条英文条目补充 title_zh / summary_zh；不覆盖原文。"""
    settings = translation_settings(config)
    if not settings.get("enabled"):
        return False
    title = (item.get("title") or "").strip()
    if not title or not is_english_text(title):
        return False

    changed = False
    if not (item.get("title_zh") or "").strip():
        zh_title = translate_text_free(title, cache, state)
        if zh_title and zh_title.strip() != title:
            item["title_zh"] = zh_title.strip()
            changed = True

    summary_src = truncate_summary(item.get("summary") or "", settings["summary_limit"])
    if summary_src and is_english_text(summary_src):
        summary_key = truncate_summary(item.get("summary") or "", settings["summary_limit"])
        if not (item.get("summary_zh") or "").strip():
            zh_summary = translate_text_free(summary_key, cache, state)
            if zh_summary and zh_summary.strip() != summary_src:
                item["summary_zh"] = zh_summary.strip()
                changed = True
    return changed


def translate_items(items: list, config: dict, cache: dict | None = None, state: dict | None = None) -> int:
    """给一批条目补翻译，返回发生变化的条目数。"""
    settings = translation_settings(config)
    if not settings.get("enabled") or not items:
        return 0
    if cache is None:
        cache = load_translation_cache()
    own_state = state is None
    if state is None:
        state = new_translation_state()
    changed = 0
    for item in items:
        try:
            if translate_item(item, config, cache, state):
                changed += 1
        except Exception as exc:
            print(f"[warn] 翻译条目失败: {exc}")
    if own_state and state.get("new"):
        save_translation_cache(cache)
    return changed


def translate_existing_days(config: dict, limit_days: int = 3) -> int:
    """补翻最近 N 天已有数据中的英文条目，写入 title_zh / summary_zh。"""
    settings = translation_settings(config)
    if not settings.get("enabled"):
        print("[i18n] 翻译已在 sources.json 中关闭")
        return 0
    limit_days = max(1, min(int(limit_days or 3), 30))
    days = load_days()[:limit_days]
    if not days:
        print("[i18n] 没有可翻译的日期数据")
        return 0
    cache = load_translation_cache()
    state = new_translation_state()
    total_changed = 0
    for day in days:
        date_str = day.get("date") or ""
        if not date_str:
            continue
        path = DATA_DIR / f"{date_str}.json"
        raw = load_json(path, None)
        if not raw or not isinstance(raw.get("items"), list):
            continue
        changed = translate_items(raw["items"], config, cache=cache, state=state)
        if changed:
            save_json(path, raw)
            total_changed += changed
            print(f"[ok] 翻译 {date_str}: {changed} 条")
    if state.get("new"):
        save_translation_cache(cache)
    print(
        f"[i18n] 补翻完成：更新 {total_changed} 条"
        f"（新译 {state.get('new', 0)} 段，缓存命中 {state.get('cache_hits', 0)} 段）"
    )
    return total_changed


# --------------------------------------------------------------------------
# 抓取 + 去重
# --------------------------------------------------------------------------

def fetch_feed(url: str):
    with requests.get(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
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
                headers={"User-Agent": UA, "Accept": accept, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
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


SINA_TECH_ARTICLE_RE = re.compile(r"/20\d{2}-\d{2}-\d{2}/doc-[^/]+\.s?html$", re.I)


def _is_sina_tech_article(url: str) -> bool:
    """判断链接是否属于新浪科技的文章页（含迁移到 finance.sina.com.cn/tech/ 的地址）。"""
    try:
        p = urlsplit(url)
    except Exception:
        return False
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if host != "tech.sina.com.cn" and not (host.endswith(".sina.com.cn") and "/tech/" in p.path):
        return False
    return bool(SINA_TECH_ARTICLE_RE.search(p.path))


def _fetch_sina_tech_summary(url: str, summary_limit: int) -> str:
    if summary_limit <= 0:
        return ""
    res = http_get(url, max_bytes=256 * 1024, timeout=10, retries=0)
    if res.get("error") or res.get("status", 0) != 200:
        return ""
    try:
        parser = parse_html_features(decode_body(res.get("body", b""), res.get("content_type", "")))
        raw = parser.meta.get("og:description") or parser.meta.get("description") or ""
        return truncate_summary(html_to_text(raw), summary_limit) if raw else ""
    except Exception:
        return ""


def fetch_sina_tech_entries(url: str, limit: int = 6, summary_limit: int = SUMMARY_LIMIT) -> list:
    """自定义解析新浪科技首页列表，返回与 RSS entry 兼容的条目（不依赖已停更的 RSS）。"""
    res = http_get(
        url, max_bytes=MAX_HTML_BYTES, timeout=20, retries=1,
        accept="text/html,application/xhtml+xml,*/*;q=0.8",
    )
    if res.get("error"):
        raise ValueError(res.get("error") or "请求失败")
    if res.get("status", 0) != 200:
        raise ValueError(f"HTTP {res.get('status')}")
    text = decode_body(res.get("body", b""), res.get("content_type", ""))
    parser = parse_html_features(text)
    base = res.get("url") or url
    seen = set()
    entries = []
    now_ts = int(time.time())
    for link in parser.links:
        href = (link.get("href") or "").strip()
        title = clean_title(link.get("text") or "")
        if not href or not title or len(title) < 4:
            continue
        absu = strip_fragment(urljoin(base, href))
        if not is_safe_url(absu) or not _is_sina_tech_article(absu):
            continue
        nu = norm_url(absu)
        if nu in seen:
            continue
        seen.add(nu)
        pub = date_from_url(absu) or now_ts
        if pub > now_ts:
            pub = now_ts
        entries.append({
            "title": title,
            "link": absu,
            "summary": "",
            "published_parsed": time.gmtime(pub),
        })
    entries.sort(key=lambda e: calendar.timegm(e["published_parsed"]), reverse=True)
    enrich_n = min(len(entries), max(1, int(limit or 0)), 15)
    for entry in entries[:enrich_n]:
        entry["summary"] = _fetch_sina_tech_summary(entry["link"], summary_limit)
    return entries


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
        "error": (error or "")[:120],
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


def collect(config, seen, now_ts: float, run_date: str, full_today: bool = False) -> None:
    """抓取全部启用源。

    full_today=True 时用于「补抓今天」：忽略每个源的 limit，抓取 RSS 中
    今天（北京时间）发布的全部条目；日常定时任务仍保持每源 limit 条。
    """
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

    active_sources = enabled_sources(config)
    for src in active_sources:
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
            parser_name = (src.get("parser") or "").strip()
            if parser_name == "sina_tech":
                entries = fetch_sina_tech_entries(
                    url,
                    limit=300 if full_today else limit,
                    summary_limit=summary_limit,
                )
            else:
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

                # 日常定时任务只取每个源当前最新的 limit 条（源顺序默认按发布时间倒序）。
                # 补抓今天（full_today）则忽略 limit，遍历 RSS 全部条目，只保留今天发布的文章。
                today_start_ts = datetime.strptime(run_date, "%Y-%m-%d").replace(tzinfo=CST).timestamp()
                entry_iter = entries if full_today else entries[:limit]
                for entry in entry_iter:
                    title = clean_title(entry.get("title") or "")
                    link = (entry.get("link") or "").strip()
                    if not title or not link:
                        continue
                    if not is_safe_url(link):
                        continue

                    pub = entry_published(entry, now_ts)
                    if full_today:
                        if pub < today_start_ts:
                            continue
                    elif pub < now_ts - MAX_AGE_HOURS * 3600:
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

                mode_note = "（全量补抓今天）" if full_today else ""
                print(f"[ok] {name}: 新增 {kept} 条{mode_note}")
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
            it.pop("summary_zh", None)
            refreshed += 1
    if refreshed:
        print(f"[ok] 摘要更新 {refreshed} 条")

    # 英文条目标题与摘要翻译（免费端点，失败自动保留英文原文）
    t_cache = load_translation_cache()
    t_state = new_translation_state()
    t_changed = translate_items(items, config, cache=t_cache, state=t_state)
    if t_state.get("new"):
        save_translation_cache(t_cache)
    if t_changed or t_state.get("new") or t_state.get("cache_hits"):
        print(
            f"[ok] 翻译更新 {t_changed} 条"
            f"（新译 {t_state.get('new', 0)} 段，缓存命中 {t_state.get('cache_hits', 0)} 段）"
        )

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
            "total": len(active_sources),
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
        title = clean_title(entry.get("title") or "")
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
                title = clean_title(title_html or "")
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


def load_backfill_state():
    """读取 docs/data 中已有日报，并建立 URL -> (日期, 条目) 索引。"""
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
    return days, existing


def merge_backfill_articles(days: dict, existing: dict, name: str, category: str,
                            articles: list, now_dt: datetime) -> tuple:
    """把单个来源的全量文章合并进内存中的日期数据。

    返回 (新增数, 更新摘要数, 跳过数, 受影响日期集合, 导入的 URL 列表)。
    """
    now_ts = int(now_dt.timestamp())
    added = updated = skipped = 0
    changed_days = set()
    imported_urls = []
    for art in articles:
        link = art.get("url") or ""
        nu = norm_url(link)
        if not nu:
            continue
        imported_urls.append(nu)
        if nu in existing:
            d, it = existing[nu]
            new_summary = art.get("summary") or ""
            if new_summary and len(new_summary) > len(it.get("summary") or ""):
                it["summary"] = new_summary
                it.pop("summary_zh", None)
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
            "category": category,
            "summary": art.get("summary") or "",
            "published": pub,
            "also": [],
        }
        days[day_date]["items"].append(item)
        existing[nu] = (day_date, item)
        changed_days.add(day_date)
        added += 1
    return added, updated, skipped, changed_days, imported_urls


def save_backfill_days(days: dict, changed_days: set, now_dt: datetime) -> None:
    for d in sorted(changed_days):
        day = days[d]
        day["items"].sort(key=lambda it: it.get("published", 0), reverse=True)
        day["generated_at"] = now_dt.isoformat(timespec="seconds")
        save_json(DATA_DIR / f"{d}.json", day)


def save_backfill_seen(imported_urls: list, now_ts: int) -> None:
    """把已全量抓取到的 URL 记入 seen，避免当天日更重复抓入。"""
    if not imported_urls:
        return
    seen = load_json(SEEN_FILE, {"urls": {}, "titles": []})
    seen_urls = seen.setdefault("urls", {})
    for nu in imported_urls:
        if nu:
            seen_urls[nu] = now_ts
    cutoff = now_ts - SEEN_DAYS * 86400
    seen["urls"] = {k: v for k, v in seen_urls.items() if v >= cutoff}
    seen["titles"] = [t for t in seen.get("titles", []) if t.get("ts", 0) >= cutoff]
    save_json(SEEN_FILE, seen)


def discover_source_articles(src: dict, max_articles: int, summary_limit: int):
    """优先从博客首页做全站发现（WordPress REST / sitemap / 归档页），失败再回退到 RSS。

    直接读 Feed 往往只能拿到最近 10~20 篇；首页发现才能补齐全部历史文章。
    """
    name = src.get("name") or ""
    feed_url = (src.get("url") or "").strip()
    home_url = homepage_from_feed_url(feed_url) if feed_url else ""
    candidates = []
    for u in (home_url, feed_url):
        if u and u not in candidates:
            candidates.append(u)
    last_err = None
    for cand in candidates:
        try:
            print(f"[info] 从 {cand} 尝试全量发现：{name}")
            articles, mode = discover_all_articles(cand, max_articles, summary_limit)
            if articles:
                print(f"[info] {name} 从 {cand} 发现 {len(articles)} 篇（{mode}）")
                return articles, mode
        except Exception as exc:
            last_err = exc
            print(f"[warn] {name} 从 {cand} 发现失败：{exc}")
    if last_err:
        raise last_err
    return [], "unknown"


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
    articles, mode = discover_source_articles({"name": name, "url": url}, max_articles, summary_limit)
    if not articles:
        raise ValueError("没有发现任何文章：该站点可能没有公开的 RSS / sitemap / 归档页，或站点阻止了抓取")
    print(f"[info] 自动适配方式：{mode}，共发现 {len(articles)} 篇文章")

    now_dt = now_cst()
    now_ts = int(now_dt.timestamp())
    days, existing = load_backfill_state()
    added, updated, skipped, changed_days, imported_urls = merge_backfill_articles(
        days, existing, name, cat, articles, now_dt
    )
    save_backfill_days(days, changed_days, now_dt)
    save_backfill_seen(imported_urls, now_ts)
    render_site(config)
    print(
        f"[ok] 全量抓取完成：发现 {len(articles)} 篇；新增 {added} 篇，"
        f"更新摘要 {updated} 篇，已存在跳过 {skipped} 篇，影响 {len(changed_days)} 个日期"
    )


def backfill_sources(config: dict, categories: list, max_articles: int = MAX_BACKFILL_ARTICLES) -> None:
    """按分类批量全量抓取多个来源的历史文章，最后只渲染一次站点。"""
    wanted = {c.strip() for c in (categories or []) if c and c.strip()}
    if not wanted:
        raise ValueError("未指定要全量抓取的分类")
    selected = [
        s for s in enabled_sources(config)
        if (s.get("category") or "资讯") in wanted
    ]
    if not selected:
        raise ValueError(f"没有找到启用中的来源，分类：{', '.join(sorted(wanted))}")

    summary_limit = int((config.get("site") or {}).get("summary_limit", SUMMARY_LIMIT) or SUMMARY_LIMIT)
    max_articles = max(1, min(int(max_articles or MAX_BACKFILL_ARTICLES), MAX_BACKFILL_ARTICLES))

    now_dt = now_cst()
    now_ts = int(now_dt.timestamp())
    days, existing = load_backfill_state()
    all_imported_urls = []
    stats = []
    failures = []
    batch_t0 = time.perf_counter()

    print(f"[info] 批量全量抓取开始：分类 {', '.join(sorted(wanted))}，共 {len(selected)} 个来源，每源最多 {max_articles} 篇")
    for idx, src in enumerate(selected, 1):
        name = src.get("name") or ""
        url = src.get("url") or ""
        cat = src.get("category") or "资讯"
        t0 = time.perf_counter()
        try:
            print(f"\n[info] === [{idx}/{len(selected)}] {name} ===")
            print(f"[info] 全量抓取开始：{name} -> {url}（规则：自动适配，最多 {max_articles} 篇）")
            articles, mode = discover_source_articles(src, max_articles, summary_limit)
            if not articles:
                raise ValueError("没有发现任何文章：该站点可能没有公开的 RSS / sitemap / 归档页，或站点阻止了抓取")
            print(f"[info] 自动适配方式：{mode}，共发现 {len(articles)} 篇文章")
            added, updated, skipped, changed_days, imported_urls = merge_backfill_articles(
                days, existing, name, cat, articles, now_dt
            )
            # 每个来源完成后先落盘，避免后续某个源失败影响已完成结果
            save_backfill_days(days, changed_days, now_dt)
            all_imported_urls.extend(imported_urls)
            elapsed = time.perf_counter() - t0
            stats.append({
                "name": name, "found": len(articles), "added": added,
                "updated": updated, "skipped": skipped, "days": len(changed_days),
                "seconds": elapsed, "mode": mode,
            })
            print(
                f"[ok] {name} 全量抓取完成：发现 {len(articles)} 篇；新增 {added} 篇，"
                f"更新摘要 {updated} 篇，已存在跳过 {skipped} 篇，"
                f"影响 {len(changed_days)} 个日期，耗时 {elapsed:.1f}s"
            )
        except Exception as exc:
            elapsed = time.perf_counter() - t0
            failures.append({"name": name, "url": url, "error": str(exc), "seconds": elapsed})
            print(f"[fail] {name} 全量抓取失败（{elapsed:.1f}s）：{exc}")

    save_backfill_seen(all_imported_urls, now_ts)
    if any(s.get("added") or s.get("updated") for s in stats):
        render_site(config)

    total_added = sum(s["added"] for s in stats)
    total_updated = sum(s["updated"] for s in stats)
    total_found = sum(s["found"] for s in stats)
    total_seconds = time.perf_counter() - batch_t0
    print("\n[info] ===== 批量全量抓取汇总 =====")
    for s in stats:
        print(
            f"[ok] {s['name']}: 发现 {s['found']}，新增 {s['added']}，"
            f"更新 {s['updated']}，跳过 {s['skipped']}（{s['mode']}，{s['seconds']:.1f}s）"
        )
    for f in failures:
        print(f"[fail] {f['name']}: {f['error']}（{f['seconds']:.1f}s）")
    print(
        f"[info] 合计：{len(stats)} 个源成功，{len(failures)} 个源失败；"
        f"发现 {total_found} 篇，新增 {total_added} 篇，更新摘要 {total_updated} 篇；"
        f"总耗时 {total_seconds:.1f}s"
    )
    if not stats:
        raise ValueError("所有来源的全量抓取都失败了，请查看上方日志")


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


ADSENSE_SCRIPT = """<script async src="https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js?client=ca-pub-8053050328654704"
     crossorigin="anonymous"></script>"""

ADSENSE_AD_HTML = """          <aside class="item-ad" aria-label="广告">
            <span class="item-ad-label">广告</span>
            <ins class="adsbygoogle"
                 style="display:inline-block;width:250px;height:250px"
                 data-ad-client="ca-pub-8053050328654704"
                 data-ad-slot="8699321781"></ins>
            <script>
              (adsbygoogle = window.adsbygoogle || []).push({});
            </script>
          </aside>"""


def render_item(it: dict, day_date: str, full_time: bool = False, with_ad: bool = False) -> str:
    dt = datetime.fromtimestamp(it["published"], CST)
    if full_time:
        time_str = dt.strftime("%Y-%m-%d %H:%M")
    else:
        time_str = dt.strftime("%H:%M") if dt.strftime("%Y-%m-%d") == day_date else dt.strftime("%m-%d %H:%M")
    also = []
    for s in it.get("also", []):
        if s and s != it["source"] and s not in also:
            also.append(s)
    also_html = f'        <p class="item-also">其他来源：{esc("、".join(also))}</p>' if also else ""
    title = display_title(it)
    summary = display_summary(it)
    original_title = (it.get("title") or "").strip()
    original_summary = (it.get("summary") or "").strip()
    original_attrs = ""
    if original_title and original_title != title:
        original_attrs += f' data-title-original="{esc(original_title)}"'
    if original_summary and original_summary != summary:
        original_attrs += f' data-summary-original="{esc(original_summary)}"'
    title_tip = f' title="{esc(original_title)}"' if original_title and original_title != title else ""
    summary_tip = f' title="{esc(original_summary)}"' if original_summary and original_summary != summary else ""
    summary_html = f'        <p class="item-summary"{summary_tip}>{esc(summary)}</p>' if summary else ""
    cat = it.get("category", "")
    cat_html = f'<span class="chip chip-cat">{esc(cat)}</span>' if cat else ""
    reports_html = f'<span class="chip chip-reports">共 {len(also) + 1} 家报道</span>' if also else ""
    item_date = day_date or dt.strftime("%Y-%m-%d")
    item_attrs = (
        f'data-url="{esc(it["url"])}" data-title="{esc(title)}" data-source="{esc(it["source"])}" '
        f'data-category="{esc(cat)}" data-summary="{esc(summary)}" data-published="{int(it.get("published") or 0)}" '
        f'data-date="{esc(item_date)}" data-also="{esc("、".join(also))}"{original_attrs}'
    )
    content_html = f"""        <div class="item-meta">
          <span class="unread-dot" aria-label="未读"></span>
          <span class="chip">{esc(it["source"])}</span>{cat_html}{reports_html}
          <time class="item-time" datetime="{esc(dt.isoformat())}">{esc(time_str)}</time>
        </div>
        <h2 class="item-title"><a href="{esc(it["url"])}" target="_blank" rel="noopener noreferrer nofollow"{title_tip}>{esc(title)}</a></h2>
{summary_html}
{also_html}
        <div class="item-actions" role="group" aria-label="阅读操作">
          <button type="button" class="item-act" data-act="later" aria-pressed="false">稍后读</button>
          <button type="button" class="item-act" data-act="fav" aria-pressed="false">收藏</button>
          <button type="button" class="item-act" data-act="read" aria-pressed="false">标为已读</button>
        </div>"""
    if with_ad:
        return f"""      <article class="item item-with-ad" {item_attrs}>
        <div class="item-main">
{content_html}
        </div>
{ADSENSE_AD_HTML}
      </article>"""
    return f"""      <article class="item" {item_attrs}>
{content_html}
      </article>"""


def render_sidebar(config, day, all_days, root: str, current_date: str, active_source: str = "",
                   cutoff: str = "") -> str:
    counts = {}
    for it in day.get("items", []):
        counts[it["source"]] = counts.get(it["source"], 0) + 1

    rows = []
    # 今天有更新（当日有条目）的源优先，其余保持配置顺序靠后
    ordered_sources = sorted(
        enumerate(enabled_sources(config)),
        key=lambda pair: (0 if counts.get(pair[1]["name"], 0) > 0 else 1, pair[0]),
    )
    for _, src in ordered_sources:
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
    feed_limit = 10
    feeds_html = "\n".join(rows[:feed_limit]) if len(rows) > feed_limit else "\n".join(rows)
    feeds_more = ""
    if len(rows) > feed_limit:
        rest_rows = "\n".join(rows[feed_limit:])
        feeds_more = f"""      <details class="feed-more">
        <summary><span class="feed-more-closed">展开其余 {len(rows) - feed_limit} 个源</span><span class="feed-more-open">收起</span></summary>
        <ul class="feed-list">
{rest_rows}
        </ul>
      </details>"""

    arch = []
    for d in all_days[:MAX_DAYS_SHOWN]:
        ds = d["date"]
        wd = WEEKDAYS[datetime.strptime(ds, "%Y-%m-%d").weekday()]
        active = ' class="active"' if ds == current_date else ""
        arch.append(
            f'        <li><a{active} href="{day_page_href(ds, root, cutoff)}"><span>{ds}</span>'
            f'<span class="archive-weekday">{wd}</span></a></li>'
        )
    arch_html = "\n".join(arch) or '        <li><span class="feed-name">暂无归档</span></li>'

    friend_links = []
    for item in (config.get("site", {}).get("friend_links") or []):
        if not isinstance(item, dict):
            continue
        fname = str(item.get("name") or "").strip()
        furl = str(item.get("url") or "").strip()
        if fname and re.match(r"^https?://", furl, re.I):
            friend_links.append((fname, furl))
    friend_block = ""
    if friend_links:
        friend_items = "\n".join(
            f'        <li><a href="{esc(url)}" target="_blank" rel="noopener noreferrer nofollow">{esc(name)}</a></li>'
            for name, url in friend_links
        )
        friend_block = f"""    <div class="side-block friend-links-block" id="friend-links">
      <h2 class="side-title">友情链接</h2>
      <ul class="friend-links-list">
{friend_items}
      </ul>
    </div>
"""

    has_feed = bool((config.get("site", {}).get("base_url") or "").strip())
    subscribe_block = ""
    if has_feed:
        subscribe_block = f"""    <div class="side-block subscribe-block">
      <h2 class="side-title">订阅本站</h2>
      <div class="feed-links">
        <a href="{root}feed.xml">RSS</a>
        <a href="{root}atom.xml">Atom</a>
        <a href="{root}feed.json">JSON</a>
        <a href="{root}feed/">分类 Feed</a>
      </div>
    </div>
"""

    return f"""    <div class="side-block">
      <h2 class="side-title">订阅源</h2>
      <ul class="feed-list">
{feeds_html}
      </ul>
{feeds_more}
    </div>
    <div class="side-block" id="saved-views-block">
      <h2 class="side-title">我的关注</h2>
      <div class="saved-views-list" id="saved-views-list"></div>
      <p class="side-note" id="saved-views-empty">在工具条点「保存为关注」，把关键词、分类和屏蔽词存成快捷入口。</p>
    </div>
    <div class="side-block" id="archive">
      <h2 class="side-title">归档</h2>
      <ul class="archive-list">
{arch_html}
      </ul>
      <p class="archive-more"><a href="{root}archive/">查看全部归档 →</a></p>
      <p class="archive-more"><a href="{root}digest/">每日 / 每周简报 →</a></p>
    </div>
{friend_block}{subscribe_block}    <div class="side-block appearance-block">
      <h2 class="side-title">外观</h2>
      <div class="appearance-row"><span class="appearance-label">字号</span><div class="appearance-group">
        <button type="button" class="appearance-btn" data-setting="font" data-value="sm">小</button>
        <button type="button" class="appearance-btn is-active" data-setting="font" data-value="md">标准</button>
        <button type="button" class="appearance-btn" data-setting="font" data-value="lg">大</button>
      </div></div>
      <div class="appearance-row"><span class="appearance-label">密度</span><div class="appearance-group">
        <button type="button" class="appearance-btn is-active" data-setting="density" data-value="comfortable">舒适</button>
        <button type="button" class="appearance-btn" data-setting="density" data-value="compact">紧凑</button>
      </div></div>
      <div class="appearance-row"><span class="appearance-label">主题</span><div class="appearance-group">
        <button type="button" class="appearance-btn is-active" data-setting="theme" data-value="auto">自动</button>
        <button type="button" class="appearance-btn" data-setting="theme" data-value="light">浅色</button>
        <button type="button" class="appearance-btn" data-setting="theme" data-value="dark">深色</button>
      </div></div>
      <p class="side-note">个人 RSS 阅读器，只保留标题、短摘要和原文链接。</p>
    </div>"""


# --------------------------------------------------------------------------
# 站内筛选规则（rules.json -> 仅后台管理 + docs/rules.json 统计）
# --------------------------------------------------------------------------

def rule_terms(text) -> list:
    return [t for t in re.split(r"[\s,，、;；]+", str(text or "").lower()) if t]


def normalize_rules(raw) -> list:
    src = raw.get("rules") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    rules = []
    used = set()
    for i, r in enumerate(src or []):
        if not isinstance(r, dict):
            continue
        name = str(r.get("name") or "").strip() or f"规则 {i + 1}"
        rid = str(r.get("id") or ("r-" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:8])).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", rid) or rid in used:
            base = "r-" + hashlib.sha1(rid.encode("utf-8")).hexdigest()[:8]
            rid = base
            n = 2
            while rid in used:
                rid = f"{base}-{n}"
                n += 1
        used.add(rid)
        rules.append({
            "id": rid,
            "name": name,
            "include": str(r.get("include") or "").strip(),
            "exclude": str(r.get("exclude") or "").strip(),
            "category": str(r.get("category") or "").strip(),
            "enabled": r.get("enabled", True) is not False,
        })
    return rules


def rule_matches_item(rule: dict, item: dict) -> bool:
    cat = rule.get("category") or ""
    if cat and (item.get("category") or "") != cat:
        return False
    hay = " ".join([
        item.get("title") or "",
        item.get("summary") or "",
        item.get("source") or "",
        item.get("category") or "",
        " ".join(item.get("also") or []),
    ]).lower()
    for term in rule_terms(rule.get("include")):
        if term not in hay:
            return False
    for term in rule_terms(rule.get("exclude")):
        if term in hay:
            return False
    return True


def rules_with_stats(days: list) -> list:
    rules = normalize_rules(load_json(RULES_FILE, {"rules": []}))
    if not rules:
        return []
    latest_date = days[0]["date"] if days else now_cst().strftime("%Y-%m-%d")
    latest_dt = datetime.strptime(latest_date, "%Y-%m-%d")
    week_start = (latest_dt - timedelta(days=6)).strftime("%Y-%m-%d")
    out = []
    for rule in rules:
        total = today = last7 = 0
        for day in days:
            d = day.get("date", "")
            for it in day.get("items", []):
                if rule_matches_item(rule, it):
                    total += 1
                    if d == latest_date:
                        today += 1
                    if d >= week_start:
                        last7 += 1
        row = dict(rule)
        row["stats"] = {"total": total, "today": today, "last7": last7}
        out.append(row)
    return out


def write_public_rules(rules_public: list) -> str:
    payload = {
        "version": 1,
        "generated_at": now_cst().isoformat(timespec="seconds"),
        "rules": rules_public,
    }
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    (DOCS / "rules.json").write_text(text, encoding="utf-8")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]


# --------------------------------------------------------------------------
# 本站 Feed 输出：RSS / Atom / JSON Feed + 分类 Feed
# --------------------------------------------------------------------------

def feed_items(days: list, category: str = "", max_items: int = 60) -> list:
    rows = []
    for day in days:
        for it in day.get("items", []):
            if category and (it.get("category") or "") != category:
                continue
            rows.append(it)
            if len(rows) >= max_items * 3:
                break
        if len(rows) >= max_items * 3:
            break
    rows.sort(key=lambda it: int(it.get("published") or 0), reverse=True)
    return rows[:max_items]


def feed_category_names(config: dict, days: list) -> list:
    names = []

    def add(value):
        v = (value or "").strip()
        if v and v not in names:
            names.append(v)

    for src in enabled_sources(config):
        add(src.get("category") or "资讯")
    for day in reversed(days):
        for it in day.get("items", []):
            add(it.get("category"))
    return names


def _rss_xml(site: dict, base: str, feed_url: str, title: str, description: str, items: list) -> str:
    entries = []
    for it in items:
        dt = datetime.fromtimestamp(int(it.get("published") or 0), CST)
        also = [s for s in (it.get("also") or []) if s and s != it.get("source")]
        desc = display_summary(it)
        if also:
            desc = (desc + " " if desc else "") + f"（共 {len(also) + 1} 家报道）"
        entries.append(f"""    <item>
      <title>{esc(display_title(it))}</title>
      <link>{esc(it.get("url", ""))}</link>
      <guid isPermaLink="true">{esc(it.get("url", ""))}</guid>
      <pubDate>{esc(dt.strftime("%a, %d %b %Y %H:%M:%S %z"))}</pubDate>
      <description>{esc(desc)}</description>
      <category>{esc(it.get("category", ""))}</category>
      <source>{esc(it.get("source", ""))}</source>
    </item>""")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{esc(title)}</title>
    <link>{esc(base)}/</link>
    <atom:link href="{esc(feed_url)}" rel="self" type="application/rss+xml"/>
    <description>{esc(description)}</description>
    <language>zh-cn</language>
    <lastBuildDate>{esc(datetime.fromtimestamp(int(items[0].get("published") or 0), CST).strftime("%a, %d %b %Y %H:%M:%S %z") if items else now_cst().strftime("%a, %d %b %Y %H:%M:%S %z"))}</lastBuildDate>
{chr(10).join(entries)}
  </channel>
</rss>
"""


def _atom_xml(site: dict, base: str, feed_url: str, title: str, description: str, items: list) -> str:
    entries = []
    for it in items:
        dt = datetime.fromtimestamp(int(it.get("published") or 0), CST)
        summary = display_summary(it)
        also = [s for s in (it.get("also") or []) if s and s != it.get("source")]
        entries.append(f"""  <entry>
    <id>{esc(it.get("url", ""))}</id>
    <title>{esc(display_title(it))}</title>
    <link href="{esc(it.get("url", ""))}"/>
    <updated>{esc(dt.isoformat())}</updated>
    <published>{esc(dt.isoformat())}</published>
    <summary>{esc(summary)}</summary>
    <category term="{esc(it.get("category", ""))}"/>
    <author><name>{esc(it.get("source", ""))}</name></author>
  </entry>""")
    updated = datetime.fromtimestamp(int(items[0].get("published") or 0), CST).isoformat() if items else now_cst().isoformat()
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>{esc(title)}</title>
  <subtitle>{esc(description)}</subtitle>
  <link href="{esc(base)}/"/>
  <link href="{esc(feed_url)}" rel="self"/>
  <id>{esc(base)}/</id>
  <updated>{esc(updated)}</updated>
  <language>zh-CN</language>
{chr(10).join(entries)}
</feed>
"""


def _json_feed(site: dict, base: str, feed_url: str, title: str, description: str, items: list) -> str:
    rows = []
    for it in items:
        dt = datetime.fromtimestamp(int(it.get("published") or 0), CST)
        rows.append({
            "id": it.get("url", ""),
            "url": it.get("url", ""),
            "title": display_title(it),
            "summary": display_summary(it),
            "content_text": display_summary(it),
            "date_published": dt.isoformat(),
            "authors": [{"name": it.get("source", "")}],
            "tags": [t for t in [it.get("category", ""), it.get("source", "")] if t],
        })
    payload = {
        "version": "https://jsonfeed.org/version/1.1",
        "title": title,
        "home_page_url": base + "/",
        "feed_url": feed_url,
        "description": description,
        "language": "zh-CN",
        "items": rows,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def write_feed(config, days) -> None:
    base = (config.get("site", {}).get("base_url") or "").rstrip("/")
    if not base:
        return
    site = config.get("site", {})
    site_title = site.get("title", "RSS 读报")
    site_sub = site.get("subtitle", "每日科技新闻 · 自动抓取去重")
    if FEED_DIR.exists():
        shutil.rmtree(FEED_DIR)
    FEED_DIR.mkdir(parents=True, exist_ok=True)

    all_items = feed_items(days, max_items=60)
    (DOCS / "feed.xml").write_text(_rss_xml(site, base, base + "/feed.xml", site_title, site_sub, all_items), encoding="utf-8")
    (DOCS / "atom.xml").write_text(_atom_xml(site, base, base + "/atom.xml", site_title, site_sub, all_items), encoding="utf-8")
    (DOCS / "feed.json").write_text(_json_feed(site, base, base + "/feed.json", site_title, site_sub, all_items), encoding="utf-8")

    categories = feed_category_names(config, days)
    feed_rows = [{
        "name": "全站",
        "category": "",
        "slug": "",
        "rss": "../feed.xml",
        "atom": "../atom.xml",
        "json": "../feed.json",
        "count": len(all_items),
    }]
    for cat in categories:
        slug = category_slug(cat)
        items = feed_items(days, category=cat, max_items=60)
        title = f"{site_title} · {cat}"
        desc = f"{site_sub} · 分类：{cat}"
        (FEED_DIR / f"{slug}.xml").write_text(_rss_xml(site, base, f"{base}/feed/{slug}.xml", title, desc, items), encoding="utf-8")
        (FEED_DIR / f"{slug}.atom.xml").write_text(_atom_xml(site, base, f"{base}/feed/{slug}.atom.xml", title, desc, items), encoding="utf-8")
        (FEED_DIR / f"{slug}.json").write_text(_json_feed(site, base, f"{base}/feed/{slug}.json", title, desc, items), encoding="utf-8")
        feed_rows.append({
            "name": cat,
            "category": cat,
            "slug": slug,
            "rss": f"{slug}.xml",
            "atom": f"{slug}.atom.xml",
            "json": f"{slug}.json",
            "count": len(items),
        })

    rows_html = []
    for row in feed_rows:
        rows_html.append(
            f'      <div class="feed-index-row"><div class="feed-index-name">{esc(row["name"])}'
            f'<span class="feed-index-count">{row["count"]} 条</span></div>'
            f'<div class="feed-index-links">'
            f'<a href="{esc(row["rss"])}">RSS</a>'
            f'<a href="{esc(row["atom"])}">Atom</a>'
            f'<a href="{esc(row["json"])}">JSON Feed</a>'
            f'</div></div>'
        )
    page = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,follow">
<title>订阅 Feed · {esc(site_title)}</title>
<link rel="icon" type="image/svg+xml" href="../static/favicon.svg">
<link rel="icon" type="image/png" sizes="32x32" href="../static/favicon-32x32.png">
<link rel="apple-touch-icon" sizes="180x180" href="../static/apple-touch-icon.png">
<link rel="stylesheet" href="../static/style.css">
</head>
<body data-root="../">
<header class="topbar"><div class="topbar-inner">
  <div class="brand-b">
    <a class="brand-b-main" href="../index.html" aria-label="reader.tessra.de 首页">
      <svg class="seal-b" viewBox="0 0 42 42" aria-hidden="true">
        <defs>
          <linearGradient id="sealGrad" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0" stop-color="#5d6de8"/><stop offset=".55" stop-color="#4a59d9"/><stop offset="1" stop-color="#3542b4"/>
          </linearGradient>
          <linearGradient id="sealHi" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stop-color="#fff" stop-opacity=".26"/><stop offset="1" stop-color="#fff" stop-opacity="0"/>
          </linearGradient>
        </defs>
        <rect x="1" y="1" width="40" height="40" rx="12" fill="url(#sealGrad)"/>
        <rect x="1" y="1" width="40" height="40" rx="12" fill="url(#sealHi)"/>
        <rect x="1.5" y="1.5" width="39" height="39" rx="11.5" fill="none" stroke="rgba(255,255,255,.32)" stroke-width="1"/>
        <rect x="5" y="5" width="32" height="32" rx="8.5" fill="none" stroke="rgba(255,255,255,.34)" stroke-width="1.1"/>
        <text x="21" y="28.4" text-anchor="middle" font-family="Georgia, 'Times New Roman', serif" font-size="22" font-style="italic" font-weight="700" fill="#fff">R</text>
      </svg>
      <span class="bb-text"><span class="bb-top">reader</span><span class="bb-bottom">tessra.de</span></span>
    </a>
    <span class="bb-rule" aria-hidden="true"></span>
    <span class="bb-sub">{esc(site_sub)}</span>
  </div>
  <div class="topbar-right"><a class="top-link" href="../index.html">返回阅读页</a></div>
</div></header>
<main class="feed-index-page">
  <div class="content">
    <div class="content-head">
      <h1>本站订阅 Feed</h1>
      <p class="content-sub">RSS 2.0 / Atom / JSON Feed，全站与各分类均可被外部阅读器订阅；只输出标题、短摘要和原文链接。</p>
    </div>
    <div class="feed-index-list">
{chr(10).join(rows_html)}
    </div>
    <p class="feed-index-note">全站订阅地址：<code>{esc(base)}/feed.xml</code> · Atom：<code>{esc(base)}/atom.xml</code> · JSON：<code>{esc(base)}/feed.json</code></p>
  </div>
</main>
<footer class="footer"><p>个人 RSS 阅读器，文章版权归原作者及原媒体所有。</p></footer>
</body>
</html>
"""
    (FEED_DIR / "index.html").write_text(page, encoding="utf-8")


def ensure_source_health(config) -> None:
    """没有跑过抓取时也保证后台能读到一份来源健康数据（标记为 untested）。"""
    health = load_json(HEALTH_FILE, {})
    if not isinstance(health, dict):
        health = {}
    old_sources = health.get("sources") if isinstance(health.get("sources"), dict) else {}
    new_sources = {}
    changed = not HEALTH_FILE.exists()
    now_iso = now_cst().isoformat(timespec="seconds")
    for src in enabled_sources(config):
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
            title_text = display_title(it)
            summary_text = display_summary(it)
            row = {
                "u": url,
                "t": title_text,
                "s": summary_text,
                "src": it.get("source") or "",
                "c": it.get("category") or "",
                "d": d,
                "ts": int(it.get("published") or 0),
                "a": also,
            }
            if (it.get("title") or "") != title_text:
                row["to"] = it.get("title") or ""
            if (it.get("summary") or "") != summary_text:
                row["so"] = it.get("summary") or ""
            parts.setdefault(bucket, []).append(row)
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

    for src in enabled_sources(config):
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
    for asset in ("favicon.svg", "favicon.ico", "favicon-32x32.png", "apple-touch-icon.png"):
        asset_src = TEMPLATES / asset
        if asset_src.exists():
            (DOCS / "static" / asset).write_bytes(asset_src.read_bytes())
    if (TEMPLATES / "favicon.ico").exists():
        (DOCS / "favicon.ico").write_bytes((TEMPLATES / "favicon.ico").read_bytes())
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
    cutoff = archive_cutoff(config)
    keep_days = archive_keep_days(config)
    rules_public = rules_with_stats(days)
    rules_ver = write_public_rules(rules_public)
    search_ver = build_search_index(days)
    category_tabs = build_category_tabs(config, days)
    site = config.get("site", {})
    site_title = site.get("title", "RSS 读报")
    site_sub = site.get("subtitle", "每日科技新闻 · 自动抓取去重")
    has_feed = bool((site.get("base_url") or "").strip())
    today = now_cst().strftime("%Y-%m-%d")
    page_size = max(1, int(site.get("page_size", 20) or 20))
    sidebar_day = days[0] if days else {"date": today, "items": []}
    active_source_count = len(enabled_sources(config))
    footer_text = (
        "本站是一个个人 RSS 阅读器，仅展示标题、短摘要片段与原文链接，"
        "文章版权归原作者及原媒体所有。 · 由 GitHub Actions 每日自动更新"
    )

    def feed_link_html(root: str) -> str:
        return f'<a class="top-link" href="{root}feed.xml">RSS 订阅</a>' if has_feed else ""

    def feed_alternate_html(root: str) -> str:
        if not has_feed:
            return ""
        return (
            f'<link rel="alternate" type="application/rss+xml" title="{esc(site_title)} RSS" href="{root}feed.xml">\n'
            f'<link rel="alternate" type="application/atom+xml" title="{esc(site_title)} Atom" href="{root}atom.xml">\n'
            f'<link rel="alternate" type="application/feed+json" title="{esc(site_title)} JSON Feed" href="{root}feed.json">'
        )

    def today_data_url(root: str) -> str:
        if not days:
            return ""
        return f"{root}data/{sidebar_day['date']}.json"

    def fill_template(tpl: str, repl: dict) -> str:
        out = tpl
        for k, v in repl.items():
            out = out.replace("{{" + k + "}}", v)
        return out

    def common_repl(root: str, title_text: str, heading: str, sub: str, items_html: str,
                    pager_html: str, current_date: str = "", active_source: str = "",
                    sidebar_day_override: dict | None = None, adsense_script: str = "") -> dict:
        day_for_side = sidebar_day_override or sidebar_day
        return {
            "TITLE": esc(title_text),
            "SITE_TITLE": esc(site_title),
            "SITE_SUBTITLE": esc(site_sub),
            "ROOT": root,
            "STYLE_VER": style_ver,
            "APP_VER": app_ver,
            "SEARCH_VER": search_ver,
            "ADSENSE_SCRIPT": adsense_script,
            "CATEGORY_TABS": category_tabs,
            "TODAY_DATA_URL": esc(today_data_url(root)),
            "PAGE_HEADING": esc(heading),
            "PAGE_SUB": esc(sub),
            "SIDEBAR": render_sidebar(config, day_for_side, days, root, current_date,
                                       active_source=active_source, cutoff=cutoff),
            "ITEMS": items_html,
            "PAGER": pager_html,
            "FEED_LINK": feed_link_html(root),
            "FEED_ALTERNATE": feed_alternate_html(root),
            "TODAY_LABEL": esc(today),
            "FOOTER": esc(footer_text),
        }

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

        sub_parts = [f"共 {len(all_items)} 条", f"订阅 {active_source_count} 个源"]
        if total_pages > 1:
            sub_parts.append(f"第 {page} / {total_pages} 页")
        if updated:
            sub_parts.append(f"更新于 {updated}")

        if items:
            items_html = "\n".join(
                render_item(it, d, with_ad=(idx == 0)) for idx, it in enumerate(items)
            )
        else:
            items_html = '      <p class="empty">今天还没有抓到新内容，稍后再来看看。</p>'
        pager_html = render_pager(d, page, total_pages, root, is_index)

        title_text = f"{heading} · {site_title}" if not is_index else f"{site_title} · {site_sub}"
        if page > 1:
            title_text = f"第 {page} 页 · {title_text}"

        repl = common_repl(root, title_text, heading, " · ".join(sub_parts), items_html,
                           pager_html, current_date=d,
                           adsense_script=ADSENSE_SCRIPT if items else "")
        return fill_template(page_tpl, repl)

    # 近期逐日页面；早于 cutoff 的旧日期不再生成逐日 HTML（归档到 /archive/YYYY/）
    recent_daily_days = []
    for day in days:
        d = day["date"]
        out_dir = DIGEST_DIR / d
        if d < cutoff:
            if out_dir.exists():
                shutil.rmtree(out_dir)
            continue
        recent_daily_days.append(day)
        total_pages = max(1, (len(day.get("items", [])) + page_size - 1) // page_size)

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

    # ------------------------------------------------------------------
    # 全部归档：年历 / 按年月浏览（JS 切换年份）+ 年度归档页
    # ------------------------------------------------------------------
    archive_dir = ARCHIVE_DIR
    if archive_dir.exists():
        shutil.rmtree(archive_dir)
    archive_dir.mkdir(parents=True, exist_ok=True)
    total_items = sum(len(d.get("items", [])) for d in days)
    by_year = {}
    for day in days:
        by_year.setdefault(day["date"][:4], []).append(day)

    archived_years = {}
    for year, ydays in by_year.items():
        old = [d for d in ydays if d["date"] < cutoff]
        if old:
            archived_years[year] = sorted(old, key=lambda x: x["date"])

    years_sorted = sorted(by_year.keys(), reverse=True)
    default_year = years_sorted[0] if years_sorted else today[:4]
    year_tabs_html = []
    year_panels_html = []
    cal = calendar.Calendar(firstweekday=0)
    for year in years_sorted:
        ydays = by_year[year]
        counts_by_date = {d["date"]: len(d.get("items", [])) for d in ydays}
        year_total = sum(counts_by_date.values())
        active = year == default_year
        year_tabs_html.append(
            f'<button type="button" class="archive-year-tab{" is-active" if active else ""}" '
            f'data-year="{esc(year)}" aria-pressed="{"true" if active else "false"}">{esc(year)} 年</button>'
        )
        months_html = []
        ynum = int(year)
        for month in range(1, 13):
            month_total = 0
            month_days = 0
            weeks_html = []
            for week in cal.monthdayscalendar(ynum, month):
                cells = []
                for daynum in week:
                    if daynum == 0:
                        cells.append('<span class="calendar-day is-blank" aria-hidden="true"></span>')
                        continue
                    ds = f"{year}-{month:02d}-{daynum:02d}"
                    if ds in counts_by_date:
                        cnt = counts_by_date[ds]
                        month_total += cnt
                        month_days += 1
                        heat = 0
                        if cnt >= 20:
                            heat = 4
                        elif cnt >= 10:
                            heat = 3
                        elif cnt >= 4:
                            heat = 2
                        elif cnt > 0:
                            heat = 1
                        href = f"../d/{ds}/" if ds >= cutoff else f"{year}/#day-{ds}"
                        cells.append(
                            f'<a class="calendar-day has-day heat-{heat}" href="{esc(href)}" '
                            f'title="{esc(ds)}：{cnt} 条" aria-label="{esc(ds)}，{cnt} 条">'
                            f'<span class="calendar-daynum">{daynum}</span><span class="calendar-count">{cnt}</span></a>'
                        )
                    else:
                        cells.append(f'<span class="calendar-day"><span class="calendar-daynum">{daynum}</span></span>')
                weeks_html.append(f'<div class="calendar-week">{"".join(cells)}</div>')
            months_html.append(
                f'<div class="calendar-month">'
                f'<div class="calendar-month-head"><span class="calendar-month-title">{month} 月</span>'
                f'<span class="calendar-month-count">{month_days} 天 · {month_total} 条</span></div>'
                f'<div class="calendar-weekdays"><span>一</span><span>二</span><span>三</span><span>四</span><span>五</span><span>六</span><span>日</span></div>'
                f'<div class="calendar-weeks">{"".join(weeks_html)}</div>'
                f'</div>'
            )
        year_link = ""
        if year in archived_years:
            year_link = f'<a class="archive-year-link" href="{esc(year)}/">查看 {esc(year)} 年度归档页 →</a>'
        year_panels_html.append(
            f'<section class="archive-year-panel" data-year="{esc(year)}" data-total-days="{len(ydays)}" data-total-items="{year_total}"{"" if active else " hidden"}>'
            f'<div class="archive-year-head"><h2>{esc(year)} 年</h2>'
            f'<span class="archive-year-meta">{len(ydays)} 天 · {year_total} 条</span>{year_link}</div>'
            f'<div class="calendar-grid">{"".join(months_html)}</div>'
            f'</section>'
        )

    if year_panels_html:
        archive_items = (
            '    <div class="archive-page archive-calendar-page">\n'
            '      <p class="archive-calendar-hint">按年份切换月历；带数字的日期可以点击查看当天条目，颜色越深表示当天条目越多。'
            '早于逐日保留期的日期已并入年度归档页。</p>\n'
            f'      <div class="archive-year-tabs" role="group" aria-label="选择归档年份">{"".join(year_tabs_html)}</div>\n'
            f'      <div class="archive-year-panels">{"".join(year_panels_html)}</div>\n'
            '    </div>\n'
            "    <script>\n"
            "(function () {\n"
            "  var tabs = Array.prototype.slice.call(document.querySelectorAll('.archive-year-tab'));\n"
            "  var panels = Array.prototype.slice.call(document.querySelectorAll('.archive-year-panel'));\n"
            "  function showYear(year) {\n"
            "    tabs.forEach(function (t) {\n"
            "      var on = t.getAttribute('data-year') === year;\n"
            "      t.classList.toggle('is-active', on);\n"
            "      t.setAttribute('aria-pressed', on ? 'true' : 'false');\n"
            "    });\n"
            "    panels.forEach(function (p) { p.hidden = p.getAttribute('data-year') !== year; });\n"
            "  }\n"
            "  tabs.forEach(function (t) {\n"
            "    t.addEventListener('click', function () { showYear(t.getAttribute('data-year')); });\n"
            "  });\n"
            "})();\n"
            "</script>"
        )
    else:
        archive_items = '      <p class="empty">暂无归档。</p>'
    archive_repl = common_repl(
        "../", f"全部归档 · {site_title}", "全部归档",
        f"共 {len(days)} 天 · {total_items} 条 · 逐日保留最近 {keep_days} 天",
        archive_items, "", current_date="",
    )
    (archive_dir / "index.html").write_text(fill_template(page_tpl, archive_repl), encoding="utf-8")

    # 年度归档页（仅旧日期；新日期仍走 /d/YYYY-MM-DD/）
    for year in sorted(archived_years.keys(), reverse=True):
        old_days = archived_years[year]
        blocks = []
        year_items = 0
        for day in old_days:
            ds = day["date"]
            its = day.get("items", [])
            year_items += len(its)
            wd = WEEKDAYS[datetime.strptime(ds, "%Y-%m-%d").weekday()]
            items_html = "\n".join(render_item(it, ds, full_time=True) for it in its)
            blocks.append(
                f'      <section class="archive-day-block" id="day-{esc(ds)}">\n'
                f'        <h2 class="archive-day-title"><span>{esc(fmt_date_cn(ds))}</span>'
                f'<span class="archive-day-count">{len(its)} 条 · {wd}</span></h2>\n'
                f'{items_html}\n'
                f'      </section>'
            )
        if not blocks:
            blocks.append('      <p class="empty">这一年暂无归档。</p>')
        year_items_html = '<div class="archive-year-page">\n' + "\n".join(blocks) + '\n    </div>'
        repl = common_repl(
            "../../", f"{year} 年归档 · {site_title}", f"{year} 年归档",
            f"{len(old_days)} 天 · {year_items} 条 · 已合并为年度归档页",
            year_items_html, "", current_date="",
        )
        ydir = archive_dir / year
        ydir.mkdir(parents=True, exist_ok=True)
        (ydir / "index.html").write_text(fill_template(page_tpl, repl), encoding="utf-8")

    # ------------------------------------------------------------------
    # 每个订阅源的详情页：/source/<slug>/，支持分页与跳页（仅启用的源）
    # ------------------------------------------------------------------
    source_root = DOCS / "source"
    if source_root.exists():
        shutil.rmtree(source_root)
    source_root.mkdir(parents=True, exist_ok=True)
    active_sources = enabled_sources(config)
    items_by_source = {src["name"]: [] for src in active_sources}
    for day in days:
        for it in day.get("items", []):
            nm = it.get("source")
            if nm in items_by_source:
                items_by_source[nm].append((day["date"], it))

    for src in active_sources:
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
            page_title = f"{name} · {site_title}"
            if page > 1:
                page_title = f"第 {page} 页 · {page_title}"
            repl = common_repl(page_root, page_title, name, " · ".join(sub_parts),
                               src_items_html, render_pager_html(page, total_pages, first_url, pat),
                               current_date="", active_source=name)
            pdir = sdir if page == 1 else sdir / f"p{page}"
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "index.html").write_text(fill_template(page_tpl, repl), encoding="utf-8")

    # ------------------------------------------------------------------
    # 每日 / 每周简报
    # ------------------------------------------------------------------
    if DIGEST_BRIEF_DIR.exists():
        shutil.rmtree(DIGEST_BRIEF_DIR)
    DIGEST_BRIEF_DIR.mkdir(parents=True, exist_ok=True)

    def brief_counts(items: list) -> tuple:
        cats = {}
        srcs = {}
        for it in items:
            c = it.get("category") or "未分类"
            s = it.get("source") or "未知来源"
            cats[c] = cats.get(c, 0) + 1
            srcs[s] = srcs.get(s, 0) + 1
        return cats, srcs

    def brief_items_html(items: list, limit: int = 0) -> str:
        rows = sorted(items, key=lambda it: int(it.get("published") or 0), reverse=True)
        if limit:
            rows = rows[:limit]
        if not rows:
            return '        <p class="empty">这个时间段没有条目。</p>'
        lis = []
        for it in rows:
            dt = datetime.fromtimestamp(int(it.get("published") or 0), CST)
            also = [s for s in (it.get("also") or []) if s and s != it.get("source")]
            also_text = f' · 其他来源：{esc("、".join(also))}' if also else ""
            summary = truncate_summary(display_summary(it), 150)
            summary_html = f'<p class="digest-item-summary">{esc(summary)}</p>' if summary else ""
            lis.append(
                f'        <li class="digest-article">'
                f'<div class="digest-item-meta"><span class="chip">{esc(it.get("source", ""))}</span>'
                f'<span class="chip chip-cat">{esc(it.get("category", ""))}</span>'
                f'<time>{esc(dt.strftime("%m-%d %H:%M"))}</time>{also_text}</div>'
                f'<a class="digest-item-title" href="{esc(it.get("url", ""))}" target="_blank" rel="noopener noreferrer nofollow">{esc(display_title(it))}</a>'
                f'{summary_html}</li>'
            )
        return '        <ul class="digest-article-list">\n' + "\n".join(lis) + '\n        </ul>'

    def brief_body(days_subset: list, items: list, limit: int, back_href: str = "") -> str:
        cats, srcs = brief_counts(items)
        cat_chips = "".join(
            f'<span class="digest-chip">{esc(k)} <b>{v}</b></span>'
            for k, v in sorted(cats.items(), key=lambda kv: (-kv[1], kv[0]))
        ) or '<span class="digest-chip">暂无分类</span>'
        src_chips = "".join(
            f'<span class="digest-chip">{esc(k)} <b>{v}</b></span>'
            for k, v in sorted(srcs.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        ) or '<span class="digest-chip">暂无来源</span>'
        days_line = ""
        if days_subset:
            days_line = f'<p class="digest-days">覆盖日期：{esc("、".join(d["date"] for d in sorted(days_subset, key=lambda x: x["date"], reverse=True)))}</p>'
        back_html = f'<p class="digest-back"><a href="{esc(back_href)}">← 返回简报首页</a></p>' if back_href else ""
        return (
            '<div class="digest-page">\n'
            f'{back_html}\n'
            f'      {days_line}\n'
            '      <section class="digest-section"><h2>分类概览</h2>'
            f'<div class="digest-chips">{cat_chips}</div></section>\n'
            '      <section class="digest-section"><h2>活跃来源</h2>'
            f'<div class="digest-chips">{src_chips}</div></section>\n'
            f'      <section class="digest-section"><h2>最新条目{f"（展示最新 {min(limit, len(items))} / {len(items)} 条）" if limit and len(items) > limit else ""}</h2>\n'
            f'{brief_items_html(items, limit)}\n'
            '      </section>\n'
            '    </div>'
        )

    digest_entries = []
    daily_digest_entries = []
    for day in days[:14]:
        ds = day["date"]
        its = day.get("items", [])
        cats, srcs = brief_counts(its)
        body = brief_body([day], its, 40, back_href="../../../digest/")
        repl = common_repl(
            "../../../", f"每日简报 {ds} · {site_title}", f"每日简报 · {ds}",
            f"{len(its)} 条 · {len(cats)} 个分类 · {len(srcs)} 个来源",
            body, "", current_date="",
        )
        ddir = DIGEST_BRIEF_DIR / "day" / ds
        ddir.mkdir(parents=True, exist_ok=True)
        (ddir / "index.html").write_text(fill_template(page_tpl, repl), encoding="utf-8")
        daily_digest_entries.append({"date": ds, "count": len(its), "href": f"day/{ds}/"})

    weeks = {}
    for day in days:
        ds = day["date"]
        try:
            dt = datetime.strptime(ds, "%Y-%m-%d").date()
        except ValueError:
            continue
        iso = dt.isocalendar()
        key = f"{iso[0]}-W{iso[1]:02d}"
        weeks.setdefault(key, []).append(day)

    recent_week_keys = sorted(
        weeks.keys(),
        key=lambda k: (int(k.split("-W")[0]), int(k.split("-W")[1])),
        reverse=True,
    )[:12]
    weekly_digest_entries = []
    for key in recent_week_keys:
        wdays = sorted(weeks[key], key=lambda d: d["date"])
        items = [it for d in wdays for it in d.get("items", [])]
        cats, srcs = brief_counts(items)
        date_range = f"{wdays[0]['date']} ~ {wdays[-1]['date']}" if wdays else key
        body = brief_body(wdays, items, 60, back_href="../../../digest/")
        repl = common_repl(
            "../../../", f"每周简报 {key} · {site_title}", f"每周简报 · {key}",
            f"{date_range} · {len(wdays)} 天 · {len(items)} 条",
            body, "", current_date="",
        )
        wdir = DIGEST_BRIEF_DIR / "week" / key
        wdir.mkdir(parents=True, exist_ok=True)
        (wdir / "index.html").write_text(fill_template(page_tpl, repl), encoding="utf-8")
        weekly_digest_entries.append({"key": key, "date_range": date_range, "count": len(items), "href": f"week/{key}/"})

    # /digest/ 首页：今日简报 + 本周简报 + 历史入口
    if days:
        latest_day = days[0]
        latest_date = latest_day["date"]
        today_items = latest_day.get("items", [])
        latest_iso = datetime.strptime(latest_date, "%Y-%m-%d").date().isocalendar()
        cur_week_key = f"{latest_iso[0]}-W{latest_iso[1]:02d}"
        week_days = sorted(weeks.get(cur_week_key, []), key=lambda d: d["date"])
        week_items = [it for d in week_days for it in d.get("items", [])]
        week_range = f"{week_days[0]['date']} ~ {week_days[-1]['date']}" if week_days else latest_date
        today_cats, today_srcs = brief_counts(today_items)
        week_cats, week_srcs = brief_counts(week_items)
        history_daily = "".join(
            f'<li><a href="{esc(e["href"])}"><span>{esc(e["date"])}</span><span class="archive-count">{e["count"]} 条</span></a></li>'
            for e in daily_digest_entries
        )
        history_week = "".join(
            f'<li><a href="{esc(e["href"])}"><span>{esc(e["key"])}</span><span class="digest-range">{esc(e["date_range"])}</span><span class="archive-count">{e["count"]} 条</span></a></li>'
            for e in weekly_digest_entries
        )
        index_body = (
            '<div class="digest-page digest-index">\n'
            '      <section class="digest-card"><div class="digest-card-head"><h2>今日简报 · '
            f'{esc(latest_date)}</h2><a href="day/{esc(latest_date)}/">查看完整日报 →</a></div>'
            f'<p class="digest-summary-line">{len(today_items)} 条 · {len(today_cats)} 个分类 · {len(today_srcs)} 个来源</p>'
            f'<div class="digest-chips">{"".join(f"<span class=digest-chip>{esc(k)} <b>{v}</b></span>" for k, v in sorted(today_cats.items(), key=lambda kv: (-kv[1], kv[0])))}</div>'
            f'{brief_items_html(today_items, 5)}</section>\n'
            '      <section class="digest-card"><div class="digest-card-head"><h2>本周简报 · '
            f'{esc(cur_week_key)}</h2><a href="week/{esc(cur_week_key)}/">查看本周完整简报 →</a></div>'
            f'<p class="digest-summary-line">{esc(week_range)} · {len(week_items)} 条 · {len(week_cats)} 个分类 · {len(week_srcs)} 个来源</p>'
            f'<div class="digest-chips">{"".join(f"<span class=digest-chip>{esc(k)} <b>{v}</b></span>" for k, v in sorted(week_cats.items(), key=lambda kv: (-kv[1], kv[0])))}</div>'
            f'{brief_items_html(week_items, 5)}</section>\n'
            '      <div class="digest-history-grid">\n'
            f'        <section class="digest-history"><h2>最近每日简报</h2><ul class="digest-history-list">{history_daily}</ul></section>\n'
            f'        <section class="digest-history"><h2>最近每周简报</h2><ul class="digest-history-list">{history_week}</ul></section>\n'
            '      </div>\n'
            '    </div>'
        )
        digest_sub = f"今日 {latest_date} · {len(today_items)} 条 · 本周 {len(week_items)} 条"
    else:
        index_body = '<div class="digest-page"><p class="empty">暂无简报数据。</p></div>'
        digest_sub = "暂无数据"
    digest_index_repl = common_repl(
        "../", f"每日 / 每周简报 · {site_title}", "每日 / 每周简报", digest_sub,
        index_body, "", current_date="",
    )
    (DIGEST_BRIEF_DIR / "index.html").write_text(fill_template(page_tpl, digest_index_repl), encoding="utf-8")

    # 首页：最新一期（仍放在最后写，确保使用最新数据）
    if days:
        (DOCS / "index.html").write_text(build_page(days[0], "", is_index=True, page=1), encoding="utf-8")
    else:
        empty_day = {"date": today, "items": [], "generated_at": ""}
        (DOCS / "index.html").write_text(build_page(empty_day, "", is_index=True, page=1), encoding="utf-8")

    if has_feed:
        write_feed(config, days)

    # 站点体积 / 归档治理快照（后台看板展示趋势）
    total_files = 0
    total_bytes = 0
    for p in DOCS.rglob("*"):
        if p.is_file():
            total_files += 1
            try:
                total_bytes += p.stat().st_size
            except OSError:
                pass
    daily_dirs_count = 0
    if DIGEST_DIR.exists():
        daily_dirs_count = sum(1 for p in DIGEST_DIR.iterdir() if p.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.name))
    archived_days_count = sum(1 for d in days if d["date"] < cutoff)
    prev_stats = load_json(SITE_STATS_FILE, {})
    history = []
    if isinstance(prev_stats, dict) and isinstance(prev_stats.get("history"), list):
        history = [h for h in prev_stats["history"] if isinstance(h, dict) and h.get("date") and h.get("date") != today]
    snap = {
        "date": today,
        "files": total_files,
        "bytes": total_bytes,
        "daily_pages": daily_dirs_count,
        "archived_days": archived_days_count,
        "year_pages": len(archived_years),
        "total_days": len(days),
        "total_items": total_items,
    }
    history.append(snap)
    history.sort(key=lambda h: h.get("date", ""))
    history = history[-30:]
    save_json(SITE_STATS_FILE, {
        "generated_at": now_cst().isoformat(timespec="seconds"),
        "archive": {
            "keep_days": keep_days,
            "cutoff": cutoff,
            "archived_days": archived_days_count,
            "daily_days": len(recent_daily_days),
            "daily_page_dirs": daily_dirs_count,
            "year_pages": len(archived_years),
            "total_files": total_files,
            "total_bytes": total_bytes,
            "rules_version": rules_ver,
            "rules_count": len(rules_public),
        },
        "history": history,
    })

# --------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Daily RSS reader")
    parser.add_argument("--render-only", action="store_true", help="不抓取，仅按 docs/data 重新渲染页面")
    parser.add_argument("--backfill-source", default="", help="全量抓取：sources.json 中的来源名")
    parser.add_argument("--backfill-url", default="", help="全量抓取：来源地址（RSS 或博客首页，自动适配）")
    parser.add_argument("--backfill-category", default="",
                        help="批量全量抓取：按分类抓取该分类下全部启用源的历史文章，多个分类用英文逗号分隔")
    parser.add_argument("--category", default="", help="全量抓取：分类（可选，默认取 sources.json）")
    parser.add_argument("--max-articles", type=int, default=MAX_BACKFILL_ARTICLES,
                        help=f"全量抓取最多收录文章数（默认 {MAX_BACKFILL_ARTICLES}）")
    parser.add_argument("--translate-only", action="store_true",
                        help="不抓取，只补翻最近 N 天已有数据里的英文条目")
    parser.add_argument("--translate-days", type=int, default=3,
                        help="配合 --translate-only：补翻最近几天（默认 3，最多 30）")
    parser.add_argument("--refill-today", action="store_true",
                        help="补抓今天：忽略每个源 limit，抓取所有源今天发布的全部条目")
    args = parser.parse_args()

    config = load_json(SOURCES_FILE, None)
    if not config or not config.get("sources"):
        print("sources.json 缺失或没有配置 sources", file=sys.stderr)
        sys.exit(1)

    if args.translate_only:
        translate_existing_days(config, args.translate_days)
        return

    if args.backfill_category:
        categories = [c.strip() for c in args.backfill_category.split(",") if c.strip()]
        try:
            backfill_sources(config, categories, args.max_articles)
        except Exception as exc:
            print(f"[error] 批量全量抓取失败: {exc}", file=sys.stderr)
            sys.exit(1)
        return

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
        collect(config, seen, now_ts, day_str, full_today=args.refill_today)

        cutoff = now_ts - SEEN_DAYS * 86400
        seen["urls"] = {k: v for k, v in seen.get("urls", {}).items() if v >= cutoff}
        seen["titles"] = [t for t in seen.get("titles", []) if t.get("ts", 0) >= cutoff]
        save_json(SEEN_FILE, seen)

    render_site(config)
    print(f"done: {len(load_days())} day(s) in docs/")


if __name__ == "__main__":
    main()