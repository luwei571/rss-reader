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
import hashlib
import html
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import feedparser
import requests

ROOT = Path(__file__).resolve().parent
TEMPLATES = ROOT / "templates"
DOCS = ROOT / "docs"
DATA_DIR = DOCS / "data"
DIGEST_DIR = DOCS / "d"
SEEN_FILE = ROOT / "seen.json"
SOURCES_FILE = ROOT / "sources.json"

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


def clean_summary(entry, limit: int = SUMMARY_LIMIT) -> str:
    raw = entry.get("summary") or ""
    if not raw:
        content = entry.get("content") or []
        if content:
            raw = content[0].get("value", "")
    text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    for _ in range(3):  # 去掉末尾的「查看全文」之类套话
        cleaned = TAIL_BOILERPLATE_RE.sub("", text)
        if cleaned == text:
            break
        text = cleaned.strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def entry_published(entry, fallback: float) -> float:
    for key in ("published_parsed", "updated_parsed"):
        st = entry.get(key)
        if st:
            try:
                return float(calendar.timegm(st))
            except Exception:
                pass
    return fallback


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

    for src in config["sources"]:
        name = src["name"]
        url = src["url"]
        category = src.get("category", "资讯")
        limit = int(src.get("limit", 6))

        try:
            feed = fetch_feed(url)
        except Exception as exc:
            print(f"[warn] {name} 抓取失败: {exc}")
            continue

        entries = feed.entries or []
        if not entries:
            print(f"[warn] {name} 没有解析到条目")
            continue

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
        kept = 0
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


def render_item(it: dict, day_date: str) -> str:
    dt = datetime.fromtimestamp(it["published"], CST)
    time_str = dt.strftime("%H:%M") if dt.strftime("%Y-%m-%d") == day_date else dt.strftime("%m-%d %H:%M")
    also = [s for s in it.get("also", []) if s and s != it["source"]]
    also_html = f'        <p class="item-also">其他来源：{esc("、".join(also))}</p>' if also else ""
    summary_html = f'        <p class="item-summary">{esc(it["summary"])}</p>' if it.get("summary") else ""
    cat_html = f'<span class="chip chip-cat">{esc(it.get("category", ""))}</span>' if it.get("category") else ""
    return f"""      <article class="item">
        <div class="item-meta">
          <span class="chip">{esc(it["source"])}</span>{cat_html}
          <time class="item-time" datetime="{esc(dt.isoformat())}">{esc(time_str)}</time>
        </div>
        <h2 class="item-title"><a href="{esc(it["url"])}" target="_blank" rel="noopener noreferrer nofollow">{esc(it["title"])}</a></h2>
{summary_html}
{also_html}
      </article>"""


def render_sidebar(config, day, all_days, root: str, current_date: str) -> str:
    counts = {}
    for it in day.get("items", []):
        counts[it["source"]] = counts.get(it["source"], 0) + 1

    rows = []
    for src in config["sources"]:
        name = src["name"]
        c = counts.get(name, 0)
        cls = "feed-row has-items" if c else "feed-row"
        rows.append(
            f'        <li class="{cls}"><span class="feed-dot"></span>'
            f'<span class="feed-name">{esc(name)}</span>'
            f'<span class="feed-count">{c}</span></li>'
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


def render_site(config) -> None:
    page_tpl = (TEMPLATES / "page.html").read_text(encoding="utf-8")
    style = (TEMPLATES / "style.css").read_text(encoding="utf-8")
    style_ver = hashlib.sha256(style.encode("utf-8")).hexdigest()[:10]

    (DOCS / "static").mkdir(parents=True, exist_ok=True)
    (DOCS / "static" / "style.css").write_text(style, encoding="utf-8")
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
    site = config.get("site", {})
    site_title = site.get("title", "RSS 读报")
    site_sub = site.get("subtitle", "每日科技新闻 · 自动抓取去重")
    has_feed = bool((site.get("base_url") or "").strip())
    today = now_cst().strftime("%Y-%m-%d")
    page_size = max(1, int(site.get("page_size", 20) or 20))

    def day_page_url(day_date: str, page: int, root: str, is_index: bool = False) -> str:
        """某天第 page 页的链接：第 1 页是日期目录，第 2 页起是 d/<date>/p<k>/。"""
        if page <= 1:
            return f"{root}index.html" if is_index else f"{root}d/{day_date}/"
        return f"{root}d/{day_date}/p{page}/"

    def render_pager(day_date: str, page: int, total: int, root: str, is_index: bool) -> str:
        if total <= 1:
            return ""
        first_url = day_page_url(day_date, 1, root, is_index)
        pattern = f"{root}d/{day_date}/p{{n}}/"

        if page > 1:
            prev_html = (
                f'<a class="pg-btn" href="{day_page_url(day_date, page - 1, root, is_index)}" '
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
                nums_html.append(
                    f'<a class="pg-num" href="{day_page_url(day_date, n, root, is_index)}" '
                    f'aria-label="第 {n} 页">{n}</a>'
                )
            last = n

        if page < total:
            next_html = (
                f'<a class="pg-btn" href="{day_page_url(day_date, page + 1, root, is_index)}" '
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
    args = parser.parse_args()

    config = load_json(SOURCES_FILE, None)
    if not config or not config.get("sources"):
        print("sources.json 缺失或没有配置 sources", file=sys.stderr)
        sys.exit(1)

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