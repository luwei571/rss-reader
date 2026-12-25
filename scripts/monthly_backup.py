#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build a monthly data snapshot zip for GitHub Releases.

Includes:
  manifest.json
  sources.json
  seen.json
  data/YYYY-MM-DD.json

Usage:
  python scripts/monthly_backup.py --month 2026-12 --out-dir /tmp/rss-backup
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CST = timezone(timedelta(hours=8))


def fmt_time(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S（北京时间）")


def build(month: str, out_dir: Path) -> dict:
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        raise SystemExit(f"月份格式应为 YYYY-MM，收到：{month}")

    data_dir = ROOT / "docs" / "data"
    data_files = sorted(data_dir.glob("????-??-??.json"))
    sources_path = ROOT / "sources.json"
    seen_path = ROOT / "seen.json"
    rules_path = ROOT / "rules.json"

    if not data_files:
        raise SystemExit(f"没有找到每日数据：{data_dir}")
    if not sources_path.exists():
        raise SystemExit(f"缺少 {sources_path}")
    if not seen_path.exists():
        raise SystemExit(f"缺少 {seen_path}")

    sources = json.loads(sources_path.read_text(encoding="utf-8"))
    seen = json.loads(seen_path.read_text(encoding="utf-8"))

    total_items = 0
    for path in data_files:
        day = json.loads(path.read_text(encoding="utf-8"))
        items = day.get("items")
        if isinstance(items, list):
            total_items += len(items)
        else:
            raise SystemExit(f"数据文件格式异常（缺少 items 数组）：{path}")

    generated = datetime.now(CST)
    commit = os.environ.get("GITHUB_SHA", "").strip()
    source_count = len(sources.get("sources") or [])
    seen_count = len(seen) if isinstance(seen, dict) else 0

    manifest = {
        "schema": "rss-reader-backup-v1",
        "month": month,
        "generated_at": generated.isoformat(timespec="seconds"),
        "commit": commit,
        "data_files": len(data_files),
        "articles": total_items,
        "sources": source_count,
        "seen_urls": seen_count,
        "includes": [
            "manifest.json",
            "sources.json",
            "seen.json",
            "rules.json",
            "data/YYYY-MM-DD.json",
        ],
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"rss-reader-data-{month}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        zf.write(sources_path, "sources.json")
        zf.write(seen_path, "seen.json")
        if rules_path.exists():
            zf.write(rules_path, "rules.json")
        for path in data_files:
            zf.write(path, f"data/{path.name}")

    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    sha_path = out_dir / f"{zip_path.name}.sha256"
    sha_path.write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")

    size_mb = zip_path.stat().st_size / (1024 * 1024)
    notes = f"""## RSS 阅读器数据备份 {month}

- 生成时间：{fmt_time(generated)}
- 提交：`{commit or "unknown"}`
- 每日数据：{len(data_files)} 个日期，共 {total_items} 条
- 订阅源：{source_count} 个
- 去重记录：{seen_count} 条 URL
- 压缩包：`{zip_path.name}`（{size_mb:.2f} MB）
- SHA-256：`{digest}`

### 包含内容

- `manifest.json`：备份统计信息
- `sources.json`：站点与订阅源配置
- `seen.json`：跨天去重记录
- `rules.json`：站内规则（如存在）
- `data/YYYY-MM-DD.json`：全部每日文章数据

### 恢复方法

1. 下载并解压 `{zip_path.name}`。
2. 把 `data/` 下的文件复制到仓库的 `docs/data/`。
3. 把 `sources.json`、`seen.json`、`rules.json` 复制到仓库根目录。
4. 执行 `python news.py --render-only` 重新生成静态页面。
5. 提交并推送到 `main`，等待 GitHub Pages 自动部署。

> 说明：备份只包含数据与配置，不包含 HTML 静态页面；页面可通过 `news.py --render-only` 重新生成。
"""
    notes_path = out_dir / "release-notes.md"
    notes_path.write_text(notes, encoding="utf-8")

    summary = {
        "month": month,
        "zip": str(zip_path),
        "sha256_file": str(sha_path),
        "notes": str(notes_path),
        "size_bytes": zip_path.stat().st_size,
        "sha256": digest,
        "data_files": len(data_files),
        "articles": total_items,
        "sources": source_count,
    }
    print(json.dumps(summary, ensure_ascii=False))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Build monthly RSS reader backup archive")
    parser.add_argument(
        "--month",
        default=datetime.now(CST).strftime("%Y-%m"),
        help="备份月份 YYYY-MM（默认北京时间当前月份）",
    )
    parser.add_argument("--out-dir", default=str(ROOT / "backup-out"), help="输出目录")
    args = parser.parse_args()
    build(args.month, Path(args.out_dir))


if __name__ == "__main__":
    main()