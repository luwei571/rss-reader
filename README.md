# RSS 读报 · 每日科技新闻 RSS Reader

[![Daily RSS Digest](https://github.com/luwei571/rss-reader/actions/workflows/daily.yml/badge.svg?branch=main)](https://github.com/luwei571/rss-reader/actions/workflows/daily.yml)
[![Monthly Data Backup](https://github.com/luwei571/rss-reader/actions/workflows/monthly-backup.yml/badge.svg?branch=main)](https://github.com/luwei571/rss-reader/actions/workflows/monthly-backup.yml)
[![Backfill Blog Archive](https://github.com/luwei571/rss-reader/actions/workflows/backfill.yml/badge.svg?branch=main)](https://github.com/luwei571/rss-reader/actions/workflows/backfill.yml)
[![Site Maintenance](https://github.com/luwei571/rss-reader/actions/workflows/maintenance.yml/badge.svg?branch=main)](https://github.com/luwei571/rss-reader/actions/workflows/maintenance.yml)
[![CodeQL](https://github.com/luwei571/rss-reader/actions/workflows/codeql.yml/badge.svg?branch=main)](https://github.com/luwei571/rss-reader/actions/workflows/codeql.yml)

一个跑在 **GitHub 公开仓库 + GitHub Pages** 上的纯文字 RSS 阅读器：GitHub Actions 每 2 小时定时抓取科技类 RSS，做三层去重后生成静态页面，直接托管为个人日报站。

- 在线地址：<https://reader.tessra.de/>（GitHub Pages 默认地址：<https://luwei571.github.io/rss-reader/>）
- 管理后台：<https://reader.tessra.de/admin/>
- 仓库：<https://github.com/luwei571/rss-reader>

- 风格：Google Reader 式，浅灰背景 + 白色面板 + 左侧订阅源/归档侧栏 + 右侧条目列表
- 纯文字：不抓取、不展示任何文章配图
- 版权口径：定位为「个人 RSS 阅读器」，只展示**标题、短摘要（默认 ≤600 字，可在后台调整）、来源、发布时间、原文链接**，不全文转载，页面带 `noindex`

## 目录结构

```
rss-reader/
├─ .github/workflows/daily.yml     # 每 2 小时抓取 + 有新内容时提交数据快照 + 构建并部署 Pages
├─ .github/workflows/deploy.yml    # push 到 main（代码/模板/数据变更）或手动触发：渲染并部署 Pages
├─ .github/workflows/backfill.yml  # 后台「全量抓取」按钮触发的历史文章回填（完成后部署 Pages）
├─ .github/workflows/maintenance.yml # 后台「仅重渲染 / 重建搜索索引」触发的维护任务（完成后部署 Pages）
├─ .github/workflows/monthly-backup.yml # 每月数据备份发布到 GitHub Releases
├─ .github/workflows/issue-automation.yml # Issue 自动化入口（推荐源 / 反馈 / 版权分诊）
├─ .github/workflows/watchdog.yml  # 每日兜底：当天日报缺失时自动补跑
├─ scripts/monthly_backup.py       # 生成月度备份 zip / sha256 / release notes
├─ scripts/issue_automation.py     # 解析 Issue 表单、校验 RSS、更新 sources.json
├─ .github/ISSUE_TEMPLATE/         # 推荐源 / 反馈 / 版权表单
├─ news.py                         # 抓取 / 自动适配 / 去重 / 渲染 / Feed / 归档 / 规则
├─ templates/admin.html            # 静态管理后台模板
├─ sources.json                  # 站点信息 + RSS 源配置
├─ rules.json                    # 站内筛选规则（后台可编辑）
├─ seen.json                     # 跨天去重记录（自动维护，勿手改）
├─ requirements.txt
├─ templates/
│  ├─ page.html                  # 页面模板
│  ├─ style.css                  # 样式（会复制到 docs/static/）
│  └─ reader.js                 # 全站搜索、筛选、关注、导入导出、外观设置
└─ docs/                         # 本地构建输出目录；Git 只跟踪 docs/data/
   ├─ .nojekyll                 # 以下页面/静态资源由 Actions 构建进 Pages 产物，不提交
   ├─ index.html                 # 最新一期
   ├─ d/YYYY-MM-DD/              # 最近 N 天逐日页（默认 365 天，超出后并入年度页）
   ├─ archive/index.html         # 归档月历（按年份切换）
   ├─ archive/YYYY/index.html    # 旧日期年度归档页（锚点 #day-YYYY-MM-DD）
   ├─ digest/index.html          # 每日 / 每周简报索引
   ├─ digest/day/YYYY-MM-DD/     # 每日简报
   ├─ digest/week/YYYY-Www/      # 每周简报
   ├─ feed.xml / atom.xml / feed.json # 全站订阅源
   ├─ feed/                      # 分类订阅源与订阅索引页
   ├─ data/YYYY-MM-DD.json       # 每日数据（Git 跟踪）
   ├─ data/source-health.json    # 每个 RSS 源的抓取健康状态（自动生成，Git 跟踪）
   ├─ data/site-stats.json       # 站点体积 / 归档治理统计与历史快照（Git 跟踪）
   ├─ rules.json                 # 规则命中统计（由根目录 rules.json 生成）
   ├─ search/index.json          # 全站搜索索引清单
   ├─ search/YYYY-YYYY.json      # 按五年分片的搜索索引（按需加载）
   ├─ static/style.css
   └─ static/reader.js
```

## 本地运行

```powershell
cd rss-reader
python -m pip install -r requirements.txt
python news.py                 # 抓取 + 生成 docs/
python news.py --render-only   # 不抓取，仅按 docs/data 重新渲染页面
python news.py --refill-today   # 补抓今天：忽略每源 limit，抓取全部源今天发布的条目

# 全量抓取某个来源的历史文章（URL 可以是 RSS 地址，也可以是博客首页）
python news.py --backfill-source "华立博客" --backfill-url "https://www.renhuali.cn/rss" --max-articles 3000

# 按分类批量全量抓取（多个分类用英文逗号分隔；优先从博客首页发现 WordPress REST / sitemap / 归档页）
python news.py --backfill-category "个人博客,经典博客" --max-articles 3000
```

打开 `docs/index.html` 即可预览。`docs/` 下除 `docs/data/` 外都是可再生的构建产物，已在 `.gitignore` 中忽略，不需要提交。

## 部署步骤（公开仓库 + Pages 直接托管）

1. 在 GitHub 新建一个**公开**仓库，例如 `rss-reader`（不要勾选初始化 README）。
2. 把本目录推上去（首次）：

   ```powershell
   git init -b main
   git add .
   git commit -m "init rss reader"
   git remote add origin https://github.com/<你的用户名>/rss-reader.git
   git push -u origin main
   ```

3. 仓库页 **Settings → Pages → Build and deployment**：
   - **Source 选 `GitHub Actions`**（不要选 `Deploy from a branch`；旧版的 `main /docs` 分支部署已停用）
   - 自定义域名（如 `reader.tessra.de`）仍在 Pages 设置中保留；`docs/CNAME` 由构建脚本生成进部署产物
4. 到 **Actions → Deploy Pages → Run workflow** 手动运行一次；或在推送代码/模板后由 `Deploy Pages` 自动触发。完成后访问 `https://<用户名>.github.io/rss-reader/` 或自定义域名。
5. （可选）把 `sources.json` 里的 `site.base_url` 改成上面的地址并提交，脚本会额外生成 `docs/feed.xml`，页面顶栏出现「RSS 订阅」入口。
6. **Actions** 页确认 `Daily RSS Digest`、`Deploy Pages` 等工作流已启用，手动点一次 `Daily RSS Digest` 的 `Run workflow` 验证。
7. 定时规则：`.github/workflows/daily.yml` 中 `cron: '0 */2 * * *'`（UTC 每 2 小时 = 北京时间每 2 小时整点）。改时间请换算成 UTC。

### 发布方式（Actions 构建并直接部署 Pages）

- 生成的 HTML、CSS、JS、搜索索引、Feed、归档页与静态资源都**不再提交到 Git**；每天只提交 `docs/data/`（日报数据、来源健康、站点统计）和 `seen.json` 作为数据快照。
- `Daily RSS Digest`、`Backfill Blog Archive`、`Site Maintenance` 在生成站点后，直接通过 `actions/upload-pages-artifact` + `actions/deploy-pages` 发布 `docs/`，不再依赖 `main` 分支的 Pages 构建。
- `Deploy Pages` 在 `main` 上的代码、模板、`sources.json`、`rules.json` 或 `docs/data/**` 变更时自动重新渲染并部署；机器人自动生成的提交带有 `[skip ci]`，避免重复触发。
- Pages 的 Source 必须是 **GitHub Actions**。如果部署失败，旧版本仍会保持在线；可在 Actions 里重新运行 `Deploy Pages`（或对应工作流）恢复。

> 说明：公开仓库 60 天无任何提交活动时，GitHub 会自动停用定时工作流。本站有新内容时会提交数据快照（`docs/data` 与 `seen.json`）；若长时间没有新增，请到 Actions 页确认工作流仍处于启用状态。

## 配置说明（sources.json）

```json
{
  "site": {
    "title": "RSS 读报",              // 站名（顶栏 Reader 右侧、页面标题）
    "subtitle": "每日科技新闻 · 自动抓取去重",
    "base_url": "https://reader.tessra.de", // 站点根地址，用于生成订阅源链接
    "page_size": 20,                 // 右侧列表每页条数（默认 20），超出自动分页
    "summary_limit": 600,            // 摘要最大字数（60～600）
    "archive_keep_days": 365,        // 逐日页保留天数（7～3650），更早日期并入年度归档页
    "friend_links": [                // 左侧栏「友情链接」，仅接受 http/https，可在后台每行一条编辑
      { "name": "Sceau", "url": "https://sceau.de/" }
    ]
  },
  "sources": [
    { "name": "少数派", "url": "https://sspai.com/feed", "category": "国内科技", "limit": 10, "enabled": true }
    // name 来源名；url RSS 地址；category 分类标签；limit 每期最多取该源最新几条（当前默认 10）；enabled=false 时不抓取、不在页面显示
  ]
}
```

当前内置多个中文科技订阅源（以 `sources.json` 为准，后台可增删、停用、排序或通过 OPML 导入导出）。单源抓取失败会自动跳过、不影响其他源。

支持自定义 HTML 解析源：在 `sources.json` 条目中加入 `"parser": "sina_tech"`，`news.py` 会直接抓取新浪科技首页列表并解析文章，不依赖已停更的官方 RSS；当前已内置「新浪科技」。

## 分页、归档月历与归档治理

- 每天右侧列表按 `site.page_size`（默认 20 条）分页，底部分页条含「上一页 / 页码 / 下一页」，以及「前往第 __ 页」输入框（输入数字回车或点跳转直接跳页）。
- 第 1 页：首页 `/`（最新一天）与 `/d/YYYY-MM-DD/`（当天归档）；第 2 页起在 `/d/YYYY-MM-DD/p2/`、`p3/` …
- **归档月历**：侧栏「归档」链接进入 `/archive/`，按年份标签切换月历，有内容的日期带条目数和热度色；近期日期进 `/d/YYYY-MM-DD/`，旧日期跳到年度归档页的对应日期锚点。
- **归档治理**：`site.archive_keep_days`（默认 365）之内保留逐日页面；更早日期不再生成逐日页，而是合并进 `/archive/YYYY/` 年度归档页（`id="day-YYYY-MM-DD"`）。每日数据 JSON 仍完整保留，归档页和简报都从这些数据生成，历史不会丢失；`docs/data/site-stats.json` 记录归档治理指标与体积历史快照。
- 左侧「订阅源」列表只显示启用的源；每个源可点击进入 `/source/<slug>/` 查看该源的全部历史文章（按时间倒序分页，支持页码跳转）。
- **每日 / 每周简报**：`/digest/` 汇总今日、本周和各日 / 各周简报，适合快速浏览当天的重要条目。

## 站内搜索、关键词过滤与阅读状态

- **全站搜索**：每页顶部都有搜索框，输入关键词后在标题、摘要、来源、分类中搜索全部历史文章（多个关键词用空格分隔，按 AND 匹配）。搜索索引由 `news.py --render-only` / 抓取脚本生成到 `docs/search/`，按五年分片，首次搜索时按需加载，纯静态、不依赖后端。
- **关键词过滤**：搜索框下方有「包含」「屏蔽」两个输入框；不搜索时只过滤当前页，搜索时作用于搜索结果。命中的关键词会高亮显示。
- **分类筛选**：工具条第三行提供「全部 + 各分类」按钮（分类来自 `sources.json` 与历史文章），在普通列表、搜索结果、收藏和稍后读视图中都可叠加筛选；切换分类后分页会重置到第 1 页。
- **阅读状态**：每篇文章下方有「稍后读」「收藏」「标为已读」按钮；点击文章标题会自动标为已读。顶部筛选标签支持 全部 / 未读 / 收藏 / 稍后读；收藏与稍后读会汇总所有页面，不局限当前页。
- **本地保存**：阅读状态存于浏览器 `localStorage`（键 `rssReaderStateV1`），不需要登录，也不会上传到服务器；换浏览器、清站点数据或隐身模式不会同步。搜索索引加载完成后，搜索和状态操作均为纯前端行为。

## 更多阅读功能

- **我的关注**：在工具条设好关键词 / 包含词 / 屏蔽词 / 分类后点「＋ 保存为关注」，侧栏会生成快捷入口并显示「今日 N」命中数；点击即恢复整套筛选条件，可随时删除。
- **站内规则**：仓库根目录 `rules.json` 定义若干筛选规则（包含词、屏蔽词、分类），构建时生成命中统计到 `docs/rules.json`，仅在后台「站内规则」卡片中查看和管理，不在前台侧栏或页面显示；命中统计口径为全部 / 今日 / 近 7 天。
- **订阅本站**：页面 `<head>` 注入 RSS / Atom / JSON Feed 自动发现；侧栏提供 `/feed.xml`、`/atom.xml`、`/feed.json` 和分类订阅索引 `/feed/`（每个分类有独立 RSS / Atom / JSON Feed，取最新 60 条）。
- **导出导入与书签清单**：后台「阅读数据与备份」卡片把当前浏览器里的已读、收藏、稍后读、关注与外观设置导出为 JSON，可按 URL 合并导入，也可生成 Netscape 书签 HTML（收藏 / 稍后读两个文件夹，可被浏览器导入）；这些操作都在本地完成，前台侧栏不再显示。
- **外观设置**：字号（小 / 标准 / 大）、列表密度（舒适 / 紧凑）、主题（自动 / 浅色 / 深色），保存在本机浏览器。
- **多家报道**：同一天同一事件被多个来源报道并合并时，条目上会显示「共 N 家报道」徽章，并列出其他来源。
- **来源健康趋势**：后台「来源健康」卡片中每条来源可展开「查看最近 N 次趋势」，显示历史柱状、每次新增 / 解析 / 耗时 / 错误原因，完整展开、不设内部滚动条。
- 全站不使用任何网页内部滚动条；侧栏、列表、后台卡片都随整页滚动。

## 来源健康

- 每次 `collect` 日常抓取后，会把每个源的状态写入 `docs/data/source-health.json`：`ok`（正常）、`empty`（无条目）、`failed`（抓取异常），并记录最近尝试/成功时间、连续异常次数、解析条目数、新增条数、耗时、错误原因和最近 30 次历史。
- 后台「来源健康」卡片读取仓库最新提交的 `docs/data/source-health.json`，异常源优先排序；上方汇总正常/失败/无条目/未检测数量、最近抓取时间、耗时与本次新增，下方每个源展示状态、连续异常次数、最近成功时间、近 14 次状态圆点和失败原因。
- `source-health.json` 由日常抓取维护；仅执行 `--render-only` 时，如果还没有该文件，会生成一份所有源均为「未检测」的占位数据；全量抓取不会覆盖日常抓取的健康记录。

## 全量抓取（自动适配，不区分博客类型）

后台每个订阅源右侧有「全量抓取」按钮：点击后先保存 `sources.json`，再触发 `Backfill Blog Archive` 工作流。

- 自动识别顺序：WordPress REST 接口（`/wp-json/wp/v2/posts`）→ RSS/Atom（页面声明的 feed、常见 feed 路径、`rel=next` 分页）→ sitemap（`robots.txt` 声明、常见 sitemap 路径、`sitemapindex` 递归）→ 首页/归档/分页链接（用 feed 最新文章的链接模式去匹配旧文）。
- 不区分具体博客程序；RSS、sitemap、WordPress 接口都没有时，会尝试遍历首页、常见归档页和分页链接，再按文章页元数据过滤非文章页面。
- 回填文章按原文发布日期写入对应的 `docs/data/YYYY-MM-DD.json`，只保存标题、短摘要（`site.summary_limit`）、来源、分类、发布时间和原文链接。
- 只按归一化 URL 去重，不走日更的相似标题合并；已存在的文章跳过，摘要更长时更新。
- 单次最多 3000 篇（`--max-articles` / workflow 输入 `max_articles` 可调小）；旧文章写入后可通过顶栏/侧栏「查看全部归档」进入。

## 去重逻辑（news.py）

1. **URL 归一**：去掉协议、`www.`、锚点、末尾斜杠，以及 `utm_* / spm / from / share / ref / fbclid` 等跟踪参数。
2. **标题相似**：去掉【】来源前缀、`|` 后缀、标点空白后，用字符 bigram Jaccard ≥ 0.62 或 `SequenceMatcher` 相似度 ≥ 0.82 判断为同一件事。
3. **跨天记忆**：`seen.json` 记录已收录的 URL 与标题（保留 30 天），同一件事第二天再被其他媒体报道也不会重复出现。
4. **当天聚合**：不同来源报道同一条新闻时合并为一条，在「其他来源」里列出。
5. 只取每个源当前最新的 `limit` 条：同一天重复运行是幂等的（不会回填旧文），当天新发布的文章会被追加。
6. 超过 72 小时的旧文跳过；同一来源不同文章标题过长时按上表阈值归一。

## 自定义

- 改站名/副标题/页面条数/摘要长度/源：编辑 `sources.json`（或直接打开站点的 `/admin/` 管理页，见下），提交后 `Deploy Pages`（或后台触发的抓取/维护工作流）会重新构建并部署；本地可运行 `python news.py --render-only` 预览。
- **英文 RSS 中文翻译（彻底免费、无需 API Key）**：默认开启，由 GitHub Actions 在执行 `news.py` 时调用免 Key 的 Google 翻译公共端点（`translate.googleapis.com`，失败时用 MyMemory 兜底），只翻译新增英文条目的标题和摘要前 150 字；中文源自动跳过。译文保存在条目字段 `title_zh` / `summary_zh`，原文字段 `title` / `summary` 不覆盖；翻译结果缓存在 `docs/data/translation-cache.json`，失败自动回退英文，不影响抓取和页面发布。前端、站内搜索与 RSS/Atom/JSON Feed 优先输出中文；英文原标题保留在页面 `title` 提示、`data-title-original` 与搜索索引中，仍可搜索英文。关闭或调整摘要长度：编辑 `sources.json` 的 `site.translation`（`enabled` / `summary_limit`）。手动补翻最近几天：`python news.py --translate-only --translate-days 3`。
- **简单后台**：`https://reader.tessra.de/admin/`（未在公开页面链接，带 `noindex`）。在页面里填 GitHub Fine-grained Token（仅授权本仓库：Contents 读写 + Actions 读写 + Metadata 只读，建议设 30～90 天有效期）。勾选「记住本机」时 Token 存当前浏览器 localStorage，下次自动连接；不勾选则只存 sessionStorage，关闭标签页即失效。不用时点「清除本机 Token」。
  - **订阅源管理**：在线增删改订阅源、来源启用 / 停用、上移 / 下移排序、改站名 / 每页条数 / 摘要长度 / 归档逐日保留天数；支持 **OPML 导出** 和 **OPML 导入**（按 RSS 地址去重合并，确认后点「保存并立即更新」生效）；点「保存并立即更新」提交 `sources.json` 并触发一次抓取。
  - **站内规则**：读写仓库 `rules.json`，可增删改规则名、包含词、屏蔽词、分类、启用状态，并展示 `docs/rules.json` 的命中统计；仅后台可见，保存后自动触发 `Site Maintenance` 的 `render` 任务。
  - **快捷操作**：立即抓取（`daily.yml`）、仅重渲染（`maintenance.yml` `task=render`）、重建搜索索引（`maintenance.yml` `task=search`）、补跑今天（`watchdog.yml`，今天日报已存在时自动跳过）。
  - **资源占用与趋势**：展示 GitHub API 配额、仓库体积、Actions 缓存 / 产物 / 近 30 天运行分钟、Pages 状态、近 14 天访问；新增「站点体积与归档治理」（读取 `docs/data/site-stats.json` 的历史快照和归档指标）与「Pages 构建时长趋势」（读取 `/pages/builds` 最近 30 次构建）。
  - **来源健康**：异常源优先排序，支持查看历史趋势柱状和明细（含失败原因）。
  - 保留月度数据备份、项目状态与 README 徽章面板；只读权限的 Token 也能查看，但保存 / 触发工作流需要写权限。
- 摘要长度：`sources.json` 里 `site.summary_limit`（默认 260 字），末尾的「查看全文 / 阅读全文 / Read more」等套话会自动去掉；抓取时还会给当天已收录条目补充更长摘要。
- 改样式：编辑 `templates/style.css` 并提交，`Deploy Pages` 会自动渲染并部署；本地可运行 `python news.py --render-only` 预览。
- 改每期条数、摘要长度、保留天数：`news.py` 顶部常量 `SUMMARY_LIMIT`、`SEEN_DAYS`、`TITLE_MEMORY_DAYS`、`MAX_AGE_HOURS`。
- 页面不设任何内部滚动条，侧栏和列表都随整页滚动，移动端自动变为单列（内容在上、侧栏在下）。

## Issue 自动化入口

仓库公开 Issues 入口，`config.yml` 关闭空白 Issue，只保留下面的表单。提交后 `.github/workflows/issue-automation.yml` 会自动处理：

- **推荐 RSS 源**（标签 `推荐源`，标题 `[推荐源] ...`）：解析表单里的来源名、RSS 地址、分类；校验地址是否为可访问的公网 RSS/Atom、是否与现有来源重复。通过后自动写入 `sources.json`（分类非法时回退为 `资讯`，每期 5 条），提交并推送 `main`，再触发一次 `Daily RSS Digest`，评论校验结果并关闭 Issue，标签改为 `自动化已处理`。重复源直接评论并关闭；校验失败或来源名冲突会评论原因、标记 `需人工处理` 并保持打开。
- **反馈 / 纠错**（标签 `反馈`，标题 `[反馈] ...`）：选「坏源 / 抓取失败」时用表单里的来源名或链接匹配 `sources.json`，逐个测试并评论诊断结果。全部可正常解析时触发一次 `Daily RSS Digest` 重跑并标记 `已触发重跑`；有源确实抓取失败则标记 `需人工处理`；重复条目、显示异常等其他类型直接标记 `需人工处理`。
- **版权 / 下架**（标签 `版权`，标题 `[下架] ...`）：只自动评论确认并标记 `需人工处理`，**不会自动删除**任何数据或订阅源，必须由维护者人工核实。

自动化所需权限都来自工作流内置 `GITHUB_TOKEN`（`contents: write`、`issues: write`、`actions: write`），不需要额外 Secret；工作流第一步会确保 `推荐源`、`反馈`、`版权`、`自动化已处理`、`需人工处理`、`已触发重跑` 这几个标签存在。为避免重复处理，已带上上述处理标签的 Issue 不会再次运行（如需重新诊断，由维护者移除标签后重新打开或加回表单标签）。

## 月度数据备份与 README 徽章（部署说明）

### 1. 月度数据备份（GitHub Releases）

- **自动时间**：`.github/workflows/monthly-backup.yml` 中 `cron: '30 1 1 * *'`（UTC 01:30 = 北京时间每月 1 日 09:30）；也支持 `workflow_dispatch` 手动触发。
- **备份内容**：`docs/data/YYYY-MM-DD.json` 全部每日数据、`sources.json`、`seen.json`、`rules.json`（存在时），以及记录统计的 `manifest.json`。不包含 HTML 静态页面（可用 `--render-only` 重建）。
- **发布约定**：Tag 为 `backup-YYYY-MM`，Release 标题为 `RSS 阅读器数据备份 YYYY-MM`，附件为 `rss-reader-data-YYYY-MM.zip` 与 `.zip.sha256`；同月重跑会用 `--clobber` 覆盖附件并更新说明。发布时传入 `--latest=false`，避免顶掉已有的 Latest Release（仓库的第一个 Release 仍可能被 GitHub 显示为 latest，这是 GitHub 的默认行为）。
- **权限**：工作流使用内置 `GITHUB_TOKEN`（`permissions: contents: write`），无需配置额外 Secret；GitHub Actions 设置中保持默认的 Workflow permissions 可用即可（若组织/仓库把默认权限收紧为只读，请确认该 workflow 的 `contents: write` 允许）。
- **手动运行**：
  - 后台登录后，「月度数据备份」卡片会列出最近 12 次备份、大小、下载 zip / SHA-256 / Release 链接；点「立即备份本月」触发工作流并轮询运行状态，点「刷新」重新读取 Releases。
  - 本地也可 `python scripts/monthly_backup.py --month 2026-12 --out-dir backup-out` 先生成离线包。
  - GitHub CLI：`gh workflow run monthly-backup.yml --repo luwei571/rss-reader --ref main`。
- **恢复方法**：下载并解压 zip → 把 `data/` 下文件复制到 `docs/data/`，`sources.json`、`seen.json`、`rules.json` 复制到仓库根目录 → 提交并推送到 `main`（`Deploy Pages` 会自动重新渲染并部署；也可到 Actions 手动运行 `Deploy Pages`）；无需提交生成的 HTML。可用 `certutil -hashfile rss-reader-data-YYYY-MM.zip SHA256` 与 `.sha256` 文件核对完整性。

### 2. README 状态徽章与后台状态面板

README 顶部已嵌入 5 个工作流徽章（Daily RSS Digest、Monthly Data Backup、Backfill Blog Archive、Site Maintenance、CodeQL），徽章 URL 规则：

```
https://github.com/luwei571/rss-reader/actions/workflows/<workflow 文件名>/badge.svg?branch=main
```

后台「项目状态与 README 徽章」卡片会预览同样的徽章、读取每个工作流最近一次运行的状态（成功 / 失败 / 运行中 / 排队中）和链接，并提供「复制徽章代码」按钮。修改工作流文件名或改仓库后，同步更新 README 顶部徽章、后台 `WORKFLOWS` 列表即可；只读权限的 Token 也能查看徽章与状态，但触发备份需要 Actions 读写权限。

## 版权与免责

本站是一个**个人 RSS 阅读器**：所有内容均来自各媒体公开发布的 RSS 源或公开网页列表，仅展示标题、短摘要和原文链接，点击即跳转至原媒体网站阅读全文。文章版权归原作者及原媒体所有。如需下架某来源，删除 `sources.json` 对应条目即可。