#!/usr/bin/env python3
"""GitHub Issue 自动化入口。

处理三类 Issue 表单：
- 推荐 RSS 源：自动校验 RSS/Atom、去重、写入 sources.json，并触发一次日常抓取。
- 反馈 / 纠错：坏源自动诊断并重跑；其他类型标记待人工处理。
- 版权 / 下架：只做自动确认和标记，绝不自动删除内容。

所有输入都视为不可信文本，只用于解析和展示，不执行任何用户提供的代码。
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import sys
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import feedparser
import requests

ROOT = Path(__file__).resolve().parent.parent
SOURCES_FILE = Path(os.environ.get("SOURCES_PATH") or (ROOT / "sources.json"))
COMMENT_FILE = ROOT / "issue-comment.md"
BOT_MARKER = "<!-- rss-reader-issue-bot -->"
ALLOWED_CATEGORIES = {"国内科技", "AI 前沿", "海外科技", "商业科技", "软件工具", "开发者"}
DEFAULT_CATEGORY = "资讯"
DEFAULT_LIMIT = 5
MAX_FEED_BYTES = 6 * 1024 * 1024
USER_AGENT = "rss-reader-issue-bot/1.0 (+https://reader.tessra.de/)"


def write_outputs(values: dict) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for key, value in values.items():
                clean = str(value).replace("\r", " ").replace("\n", " ").strip()
                f.write(f"{key}={clean}\n")
    for key, value in values.items():
        print(f"{key}={value}")


def clean_field(value: str) -> str:
    value = (value or "").strip()
    if value in ("_No response_", "No response", "无", "None", "-"):
        return ""
    return value.strip()


def parse_sections(body: str) -> dict:
    sections = {}
    current = None
    buf = []
    for line in (body or "").splitlines():
        if line.startswith("### "):
            if current is not None:
                sections[current] = clean_field("\n".join(buf))
            current = line[4:].strip()
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        sections[current] = clean_field("\n".join(buf))
    return sections


def section(sections: dict, *keys: str) -> str:
    for key in keys:
        for heading, value in sections.items():
            if heading == key or heading.startswith(key):
                return value
    return ""


def one_line(value: str, limit: int = 160) -> str:
    value = re.sub(r"\s+", " ", value or "").strip()
    value = value.replace("@", "@\u200b")
    if len(value) > limit:
        value = value[: limit - 1] + "…"
    return value


def md_code(value: str) -> str:
    return "`" + one_line(value, 240).replace("`", "'") + "`"


def extract_urls(text: str) -> list[str]:
    return re.findall(r"https?://[^\s<>()\[\]{}]+", text or "", flags=re.I)


def clean_url(raw: str) -> str:
    urls = extract_urls(raw)
    if urls:
        raw = urls[0]
    raw = (raw or "").strip().strip("<>")
    raw = raw.rstrip(".,;，。；、）)]】>\"'")
    try:
        p = urlparse(raw)
    except Exception:
        return ""
    if p.scheme.lower() not in ("http", "https") or not p.netloc:
        return ""
    if p.username or p.password:
        return ""
    return urlunparse((p.scheme.lower(), p.netloc, p.path or "/", "", p.query, ""))


def norm_feed_url(url: str) -> str:
    clean = clean_url(url)
    if not clean:
        return ""
    p = urlparse(clean)
    host = (p.hostname or "").lower().removeprefix("www.")
    path = p.path.rstrip("/") or "/"
    return f"{host}{path}?{p.query}" if p.query else f"{host}{path}"


def check_public_host(hostname: str) -> str | None:
    if not hostname:
        return "地址缺少域名"
    host = hostname.strip().lower().rstrip(".")
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".internal"):
        return "不允许使用本机或内网地址"
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return f"域名无法解析：{host}"
    addresses = []
    for info in infos:
        ip_text = info[4][0]
        if ip_text not in addresses:
            addresses.append(ip_text)
    if not addresses:
        return f"域名无法解析：{host}"
    for ip_text in addresses:
        try:
            ip = ipaddress.ip_address(ip_text)
        except ValueError:
            return f"域名解析结果异常：{host}"
        if not ip.is_global:
            return "不允许使用内网、回环或保留地址"
    return None


def validate_feed(url: str) -> tuple[bool, dict, str]:
    clean = clean_url(url)
    if not clean:
        return False, {}, "URL 格式不正确，需要 http:// 或 https:// 开头的 RSS / Atom 地址"
    p = urlparse(clean)
    host_error = check_public_host(p.hostname or "")
    if host_error:
        return False, {}, host_error
    try:
        with requests.get(
            clean,
            timeout=(8, 20),
            headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*;q=0.8"},
            stream=True,
        ) as resp:
            resp.raise_for_status()
            final_url = resp.url
            final_host = urlparse(final_url).hostname or ""
            final_error = check_public_host(final_host)
            if final_error:
                return False, {}, "重定向到了不允许的地址"
            chunks = []
            total = 0
            for chunk in resp.iter_content(64 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_FEED_BYTES:
                    return False, {}, "订阅源响应超过 6 MB，无法验证"
                chunks.append(chunk)
            body = b"".join(chunks)
            ctype = resp.headers.get("Content-Type", "")
            status = resp.status_code
    except requests.RequestException as exc:
        return False, {}, f"抓取失败：{type(exc).__name__}: {one_line(str(exc), 140)}"

    parsed = feedparser.parse(body)
    entries = list(parsed.entries or [])
    if not entries:
        return False, {}, f"没有解析到 RSS / Atom 条目（HTTP {status}，Content-Type: {one_line(ctype or '未知', 60)}）。请填写 RSS / Atom 地址，而不是网站首页。"
    feed_title = clean_field(str(parsed.feed.get("title", "") if parsed.get("feed") else ""))
    latest = ""
    try:
        latest = str(entries[0].get("title", "") or "")
    except Exception:
        latest = ""
    return True, {
        "url": final_url,
        "entries": len(entries),
        "feed_title": feed_title,
        "latest_title": latest,
    }, ""


def load_sources() -> dict:
    with open(SOURCES_FILE, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("sources.json 格式不正确")
    data.setdefault("sources", [])
    return data


def save_sources(data: dict) -> None:
    with open(SOURCES_FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def detect_mode(title: str, labels: list[str]) -> str:
    label_set = {x.strip() for x in labels if x.strip()}
    title = (title or "").strip()
    if "版权" in label_set or title.startswith("[下架]"):
        return "copyright"
    if "推荐源" in label_set or title.startswith("[推荐源]"):
        return "suggest"
    if "反馈" in label_set or title.startswith("[反馈]"):
        return "feedback"
    return "skip"


def footer() -> str:
    return (
        "\n\n---\n"
        "<sub>由 RSS 读报 Issue 自动化处理 · 如果自动判断有误，直接在本 Issue 回复即可。</sub>"
    )


def write_comment(text: str) -> None:
    COMMENT_FILE.write_text(BOT_MARKER + "\n" + text.strip() + footer() + "\n", encoding="utf-8")


def handle_suggest(sections: dict, title: str) -> dict:
    name = one_line(section(sections, "来源名"), 60)
    raw_url = section(sections, "RSS 地址")
    raw_category = one_line(section(sections, "建议分类"), 30)
    note = one_line(section(sections, "推荐理由（可选）", "推荐理由"), 300)
    if not name:
        # 用户把来源名写在标题里的兜底
        name = one_line(re.sub(r"^\[推荐源\]\s*", "", title or ""), 60)
    url = clean_url(raw_url)
    category = raw_category if raw_category in ALLOWED_CATEGORIES else DEFAULT_CATEGORY

    data = load_sources()
    sources = data.get("sources") or []
    errors = []
    if len(name) < 1 or len(name) > 60 or any(ord(ch) < 32 for ch in name):
        errors.append("来源名不能为空，且不能超过 60 个字符。")
    if not url:
        errors.append("RSS 地址格式不正确，需要以 http:// 或 https:// 开头的 RSS / Atom 地址。")

    existing_name = None
    existing_url = None
    for src in sources:
        if src.get("name", "").strip().casefold() == name.casefold():
            existing_name = src
        if url and norm_feed_url(src.get("url", "")) == norm_feed_url(url):
            existing_url = src

    if existing_url:
        write_comment(
            f"### 这个源已经在订阅列表中\n\n"
            f"来源 {md_code(existing_url.get('name', ''))} 已使用地址 {md_code(existing_url.get('url', ''))}，"
            f"无需重复添加。\n\n可以到 [RSS 读报](https://reader.tessra.de/) 左侧「订阅源」查看它的历史文章。"
        )
        return {"action": "duplicate", "label": "自动化已处理", "close": "1", "trigger_daily": "0", "source_name": existing_url.get("name", ""), "source_url": existing_url.get("url", "")}
    if existing_name:
        errors.append(f"来源名 {md_code(name)} 已存在，但 RSS 地址不同（现有地址 {md_code(existing_name.get('url', ''))}）。请换一个来源名，或由维护者确认。")

    if errors:
        write_comment(
            "### 暂时无法自动添加\n\n" + "\n".join(f"- {e}" for e in errors) +
            "\n\n请直接编辑本 Issue 的标题和内容后重新提交，或等待维护者处理。"
        )
        return {"action": "invalid", "label": "需人工处理", "close": "0", "trigger_daily": "0", "source_name": name, "source_url": url}

    ok, info, err = validate_feed(url)
    if not ok:
        write_comment(
            "### RSS 源校验失败\n\n"
            f"- 来源名：{md_code(name)}\n- 地址：{md_code(url)}\n- 原因：{one_line(err, 300)}\n\n"
            "已标记为「需人工处理」。如果地址写错了，直接编辑 Issue 内容或重新提交推荐即可。"
        )
        return {"action": "invalid", "label": "需人工处理", "close": "0", "trigger_daily": "0", "source_name": name, "source_url": url}

    final_url = clean_url(info.get("url") or "") or url
    sources.append({"name": name, "url": final_url, "category": category, "limit": DEFAULT_LIMIT})
    data["sources"] = sources
    save_sources(data)
    feed_title = clean_field(info.get("feed_title") or "")
    latest_title = clean_field(info.get("latest_title") or "")
    lines = [
        "### 已自动校验并加入订阅列表",
        "",
        f"- 来源名：{md_code(name)}",
        f"- RSS 地址：{md_code(final_url)}",
        f"- 分类：{md_code(category)} · 每期最多 {DEFAULT_LIMIT} 条",
        f"- 校验结果：抓取到 {info.get('entries', 0)} 条内容"
        + (f"，订阅源标题 {md_code(feed_title)}" if feed_title else ""),
    ]
    if latest_title:
        lines.append(f"- 最新一条：{md_code(latest_title)}")
    if note:
        lines.append(f"- 推荐理由：{md_code(note)}")
    lines += [
        "",
        "已更新 `sources.json`，并触发一次 Daily RSS Digest 抓取；通常 1～2 分钟后，左侧「订阅源」就会出现这个源。",
        "本 Issue 自动关闭；如果抓取结果有问题，直接回复或重新打开即可。",
    ]
    write_comment("\n".join(lines))
    return {
        "action": "added",
        "label": "自动化已处理",
        "close": "1",
        "trigger_daily": "1",
        "source_name": name,
        "source_url": final_url,
    }


def match_sources(sources: list[dict], where: str) -> list[dict]:
    text = (where or "").lower()
    hosts = set()
    for u in extract_urls(where or ""):
        try:
            h = (urlparse(u).hostname or "").lower().removeprefix("www.")
            if h:
                hosts.add(h)
        except Exception:
            pass
    matched = []
    for src in sources:
        name_l = src.get("name", "").strip().lower()
        src_host = urlparse(src.get("url", "")).hostname or ""
        src_host = src_host.lower().removeprefix("www.")
        hit = False
        if name_l and name_l in text:
            hit = True
        if src_host and any(h == src_host or h.endswith("." + src_host) or src_host.endswith("." + h) for h in hosts):
            hit = True
        if hit:
            matched.append(src)
    # 按名称长度倒序，避免短名字误匹配
    matched.sort(key=lambda s: len(s.get("name", "")), reverse=True)
    return matched[:5]


def handle_feedback(sections: dict) -> dict:
    kind = one_line(section(sections, "问题类型"), 80)
    where = section(sections, "涉及的来源或条目")
    detail = one_line(section(sections, "详细说明"), 400)
    data = load_sources()
    sources = data.get("sources") or []

    is_bad_source = ("坏源" in kind) or ("抓取失败" in kind)
    if not is_bad_source:
        write_comment(
            f"### 反馈已收到\n\n"
            f"- 类型：{md_code(kind or '未填写')}\n- 涉及来源或条目：{md_code(where or '未填写')}\n"
            + (f"- 说明：{md_code(detail)}\n" if detail else "") +
            "\n这类问题需要维护者查看具体页面或数据，已标记为「需人工处理」。"
        )
        return {"action": "feedback", "label": "需人工处理", "close": "0", "trigger_daily": "0", "source_name": "", "source_url": ""}

    matched = match_sources(sources, where)
    if not matched:
        write_comment(
            "### 坏源自动诊断\n\n"
            f"没能从「涉及的来源或条目」里匹配到已订阅的源：{md_code(where or '未填写')}。\n\n"
            "请把来源名写完整（与左侧「订阅源」里显示的名称一致，例如 `少数派`、`IT之家`），"
            "或者直接贴来源的 RSS 地址；已标记为「需人工处理」。"
        )
        return {"action": "feedback", "label": "需人工处理", "close": "0", "trigger_daily": "0", "source_name": "", "source_url": ""}

    lines = ["### 坏源自动诊断", ""]
    all_ok = True
    first_name = matched[0].get("name", "")
    first_url = matched[0].get("url", "")
    for src in matched:
        name = src.get("name", "")
        url = src.get("url", "")
        ok, info, err = validate_feed(url)
        if ok:
            lines.append(f"- {md_code(name)}（{md_code(url)}）：可正常解析，抓到 {info.get('entries', 0)} 条")
        else:
            all_ok = False
            lines.append(f"- {md_code(name)}（{md_code(url)}）：抓取失败 —— {one_line(err, 240)}")

    if all_ok:
        lines += [
            "",
            "这个源目前可以正常解析，可能是临时网络问题或原站暂时不可用。已触发一次 Daily RSS Digest 重跑；"
            "等待 1～2 分钟后刷新页面看看，如果仍然缺内容，直接在本 Issue 回复。",
        ]
        write_comment("\n".join(lines))
        return {"action": "feedback", "label": "已触发重跑", "close": "0", "trigger_daily": "1", "source_name": first_name, "source_url": first_url}

    lines += [
        "",
        "至少有一个源目前确实抓取失败。已标记为「需人工处理」，维护者会检查是否需要更换地址或暂时停用。",
    ]
    write_comment("\n".join(lines))
    return {"action": "feedback", "label": "需人工处理", "close": "0", "trigger_daily": "0", "source_name": first_name, "source_url": first_url}


def handle_copyright(sections: dict) -> dict:
    item = one_line(section(sections, "涉及的条目链接或来源名"), 200)
    who = one_line(section(sections, "你的身份 / 所属机构"), 120)
    detail = one_line(section(sections, "请求说明"), 400)
    write_comment(
        "### 版权 / 下架请求已收到\n\n"
        f"- 涉及内容：{md_code(item or '未填写')}\n"
        + (f"- 身份 / 机构：{md_code(who)}\n" if who else "") +
        "\n版权请求不会由机器人自动删除任何数据或订阅源，已标记为「需人工处理」，核实后由维护者处理。"
    )
    return {"action": "copyright", "label": "需人工处理", "close": "0", "trigger_daily": "0", "source_name": "", "source_url": ""}


def main() -> int:
    title = os.environ.get("ISSUE_TITLE", "")
    body = os.environ.get("ISSUE_BODY", "")
    labels = [x for x in os.environ.get("ISSUE_LABELS", "").split(",") if x.strip()]
    mode = detect_mode(title, labels)

    if mode == "skip":
        print("未识别的 Issue 类型，跳过自动化。")
        write_outputs({"action": "skip", "label": "", "close": "0", "trigger_daily": "0", "source_name": "", "source_url": ""})
        return 0

    sections = parse_sections(body)
    if mode == "suggest":
        result = handle_suggest(sections, title)
    elif mode == "feedback":
        result = handle_feedback(sections)
    elif mode == "copyright":
        result = handle_copyright(sections)
    else:
        result = {"action": "skip", "label": "", "close": "0", "trigger_daily": "0", "source_name": "", "source_url": ""}
        write_outputs(result)
        return 0

    write_outputs(result)
    print(f"issue automation mode={mode} action={result.get('action')} label={result.get('label')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
