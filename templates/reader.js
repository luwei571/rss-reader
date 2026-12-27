(function () {
  "use strict";

  var body = document.body;
  var root = body.getAttribute("data-root") || "";
  var searchVer = body.getAttribute("data-search-ver") || "";
  var todayUrl = body.getAttribute("data-today-url") || "";
  var STATE_KEY = "rssReaderStateV1";
  var PAGE_SIZE = 10;

  var digestItems = document.getElementById("digest-items");
  var readerResults = document.getElementById("reader-results");
  var searchForm = document.getElementById("reader-search");
  var searchInput = document.getElementById("reader-q");
  var clearBtn = document.getElementById("reader-clear");
  var includeInput = document.getElementById("kw-include");
  var excludeInput = document.getElementById("kw-exclude");
  var statusEl = document.getElementById("reader-tools-status");
  var headingEl = document.getElementById("page-heading");
  var subEl = document.getElementById("page-sub");
  var presetSaveBtn = document.getElementById("preset-save");
  var presetHint = document.getElementById("preset-hint");
  var filterToggle = document.getElementById("reader-filter-toggle");
  var filterPanel = document.getElementById("reader-filter-panel");
  var filterBadge = document.getElementById("reader-filter-badge");
  var presetsList = document.getElementById("saved-views-list");
  var presetsEmpty = document.getElementById("saved-views-empty");
  var dataStatus = document.getElementById("data-status");
  var importFile = document.getElementById("import-file");
  var rulesList = document.getElementById("site-rules-list");

  var origHeading = headingEl ? headingEl.textContent : "";
  var origSub = subEl ? subEl.textContent : "";
  var pageItems = Array.prototype.slice.call(document.querySelectorAll("#digest-items .item"));

  var currentFilter = "all";
  var currentCategory = "";
  var currentMode = "page"; // page | search | saved
  var query = "";
  var kwInclude = "";
  var kwExclude = "";
  var currentPage = 1;
  var currentResults = [];
  var currentEmptyText = "";
  var allSearchItems = null;
  var indexPromise = null;
  var todayItems = null;
  var todayPromise = null;
  var currentPresetId = "";
  var currentRuleId = "";
  var state = loadState();

  function $(id) { return document.getElementById(id); }

  function defaultSettings() {
    return { font: "md", density: "comfortable", theme: "auto" };
  }

  function normalizeSettings(raw) {
    var s = defaultSettings();
    if (raw && typeof raw === "object") {
      if (raw.font === "sm" || raw.font === "md" || raw.font === "lg") s.font = raw.font;
      if (raw.density === "comfortable" || raw.density === "compact") s.density = raw.density;
      if (raw.theme === "auto" || raw.theme === "light" || raw.theme === "dark") s.theme = raw.theme;
    }
    return s;
  }

  function normalizePreset(raw) {
    if (!raw || typeof raw !== "object") return null;
    var name = String(raw.name || "").trim();
    if (!name) return null;
    return {
      id: String(raw.id || ("p-" + Date.now().toString(36) + Math.random().toString(36).slice(2, 6))),
      name: name,
      query: String(raw.query || "").trim(),
      include: String(raw.include || "").trim(),
      exclude: String(raw.exclude || "").trim(),
      category: String(raw.category || "").trim()
    };
  }

  function emptyState() {
    return { read: {}, fav: {}, later: {}, meta: {}, presets: [], settings: defaultSettings() };
  }

  function loadState() {
    try {
      var raw = JSON.parse(localStorage.getItem(STATE_KEY) || "{}");
      var s = emptyState();
      if (raw && typeof raw === "object") {
        ["read", "fav", "later", "meta"].forEach(function (k) {
          if (raw[k] && typeof raw[k] === "object" && !Array.isArray(raw[k])) s[k] = raw[k];
        });
        if (Array.isArray(raw.presets)) {
          raw.presets.forEach(function (p) { var n = normalizePreset(p); if (n) s.presets.push(n); });
        }
        s.settings = normalizeSettings(raw.settings);
      }
      return s;
    } catch (e) {
      return emptyState();
    }
  }

  function saveState() {
    try { localStorage.setItem(STATE_KEY, JSON.stringify(state)); } catch (e) {}
  }

  function setStatus(text) {
    if (statusEl) statusEl.textContent = text || "";
  }

  function setHeading(title, sub) {
    if (headingEl) headingEl.textContent = title || "";
    if (subEl) subEl.textContent = sub || "";
  }

  function parseTerms(text) {
    return String(text || "").toLowerCase().split(/[\s,，、;；]+/).filter(Boolean);
  }

  function escapeRegExp(s) {
    return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  function highlightInto(el, text, terms) {
    if (!el) return;
    var value = String(text || "");
    el.textContent = "";
    if (!value) return;
    if (!terms || !terms.length) {
      el.textContent = value;
      return;
    }
    var unique = [];
    terms.forEach(function (t) { if (t && unique.indexOf(t) === -1) unique.push(t); });
    unique.sort(function (a, b) { return b.length - a.length; });
    if (!unique.length) { el.textContent = value; return; }
    var re = new RegExp(unique.map(escapeRegExp).join("|"), "gi");
    var last = 0;
    var m;
    while ((m = re.exec(value))) {
      if (m[0] === "") { re.lastIndex++; continue; }
      if (m.index > last) el.appendChild(document.createTextNode(value.slice(last, m.index)));
      var mark = document.createElement("mark");
      mark.textContent = m[0];
      el.appendChild(mark);
      last = m.index + m[0].length;
    }
    if (last < value.length) el.appendChild(document.createTextNode(value.slice(last)));
  }

  function activeHighlightTerms() {
    var terms = parseTerms(query).concat(parseTerms(kwInclude));
    var out = [];
    terms.forEach(function (t) { if (out.indexOf(t) === -1) out.push(t); });
    return out;
  }

  function metaFromEl(el) {
    return {
      url: el.getAttribute("data-url") || "",
      title: el.getAttribute("data-title") || "",
      summary: el.getAttribute("data-summary") || "",
      titleOriginal: el.getAttribute("data-title-original") || "",
      summaryOriginal: el.getAttribute("data-summary-original") || "",
      source: el.getAttribute("data-source") || "",
      category: el.getAttribute("data-category") || "",
      date: el.getAttribute("data-date") || "",
      published: parseInt(el.getAttribute("data-published") || "0", 10) || 0,
      also: (el.getAttribute("data-also") || "").split("、").filter(Boolean)
    };
  }

  function metaFromIndex(x) {
    return {
      url: x.u || "",
      title: x.t || "",
      summary: x.s || "",
      titleOriginal: x.to || "",
      summaryOriginal: x.so || "",
      source: x.src || "",
      category: x.c || "",
      date: x.d || "",
      published: Number(x.ts) || 0,
      also: Array.isArray(x.a) ? x.a.filter(Boolean) : []
    };
  }

  function itemMatches(item, qTerms, incTerms, excTerms) {
    var hay = itemHaystack(item);
    var i;
    for (i = 0; i < qTerms.length; i++) if (hay.indexOf(qTerms[i]) === -1) return false;
    for (i = 0; i < incTerms.length; i++) if (hay.indexOf(incTerms[i]) === -1) return false;
    for (i = 0; i < excTerms.length; i++) if (hay.indexOf(excTerms[i]) !== -1) return false;
    return true;
  }

  function isOn(kind, url) { return !!(state[kind] && state[kind][url]); }

  function categoryMatches(item) {
    return !currentCategory || String(item.category || "") === currentCategory;
  }

  function itemHaystack(item) {
    return [
      item.title || "",
      item.summary || "",
      item.titleOriginal || "",
      item.summaryOriginal || "",
      item.source || "",
      item.category || "",
      (item.also || []).join(" ")
    ].join(" ").toLowerCase();
  }

  function fieldsMatch(item, fields) {
    if (fields.category && String(item.category || "") !== fields.category) return false;
    var hay = itemHaystack(item);
    var inc = parseTerms(fields.include);
    var exc = parseTerms(fields.exclude);
    var i;
    for (i = 0; i < inc.length; i++) if (hay.indexOf(inc[i]) === -1) return false;
    for (i = 0; i < exc.length; i++) if (hay.indexOf(exc[i]) !== -1) return false;
    return true;
  }

  function presetMatches(item, preset) {
    if (!fieldsMatch(item, preset)) return false;
    var terms = parseTerms(preset.query);
    var hay = itemHaystack(item);
    for (var i = 0; i < terms.length; i++) if (hay.indexOf(terms[i]) === -1) return false;
    return true;
  }

  function pageItemsMeta() {
    return pageItems.map(metaFromEl);
  }

  function loadTodayData() {
    if (todayItems) return Promise.resolve(todayItems);
    if (!todayUrl) {
      todayItems = pageItemsMeta();
      renderPresets();
      return Promise.resolve(todayItems);
    }
    if (todayPromise) return todayPromise;
    todayPromise = fetch(todayUrl, { cache: "no-store" })
      .then(function (res) {
        if (!res.ok) throw new Error("HTTP " + res.status);
        return res.json();
      })
      .then(function (day) {
        var date = (day && day.date) || "";
        todayItems = ((day && day.items) || []).map(function (it) {
          var hasTitleZh = !!(it.title_zh && String(it.title_zh).trim());
          var hasSummaryZh = !!(it.summary_zh && String(it.summary_zh).trim());
          return {
            url: it.url || "",
            title: hasTitleZh ? it.title_zh : (it.title || ""),
            summary: hasSummaryZh ? it.summary_zh : (it.summary || ""),
            titleOriginal: hasTitleZh ? (it.title || "") : "",
            summaryOriginal: hasSummaryZh ? (it.summary || "") : "",
            source: it.source || "",
            category: it.category || "",
            date: date,
            published: Number(it.published) || 0,
            also: Array.isArray(it.also) ? it.also.filter(Boolean) : []
          };
        });
        renderPresets();
        return todayItems;
      })
      .catch(function () {
        todayItems = pageItemsMeta();
        renderPresets();
        return todayItems;
      });
    return todayPromise;
  }

  function presetTodayCount(preset) {
    var source = todayItems || pageItemsMeta();
    var n = 0;
    source.forEach(function (item) { if (presetMatches(item, preset)) n++; });
    return n;
  }

  function highlightPresetButtons() {
    Array.prototype.forEach.call(document.querySelectorAll(".saved-view-btn"), function (btn) {
      btn.classList.toggle("is-active", !!currentPresetId && btn.getAttribute("data-preset-id") === currentPresetId);
    });
    Array.prototype.forEach.call(document.querySelectorAll(".site-rule-btn"), function (btn) {
      btn.classList.toggle("is-active", !!currentRuleId && btn.getAttribute("data-rule-id") === currentRuleId);
    });
  }

  var presetHintTimer = null;
  function setPresetHint(text) {
    if (!presetHint) return;
    if (presetHintTimer) { clearTimeout(presetHintTimer); presetHintTimer = null; }
    presetHint.textContent = text || "";
    presetHint.hidden = !text;
    if (text) {
      presetHintTimer = setTimeout(function () {
        presetHint.textContent = "";
        presetHint.hidden = true;
        presetHintTimer = null;
      }, 4200);
    }
  }

  function renderPresets() {
    if (!presetsList) return;
    presetsList.innerHTML = "";
    var list = state.presets || [];
    if (presetsEmpty) presetsEmpty.hidden = list.length > 0;
    list.forEach(function (preset) {
      var row = document.createElement("div");
      row.className = "saved-view";
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "saved-view-btn";
      btn.setAttribute("data-preset-id", preset.id);
      btn.title = [
        preset.query ? "搜索：" + preset.query : "",
        preset.include ? "包含：" + preset.include : "",
        preset.exclude ? "屏蔽：" + preset.exclude : "",
        preset.category ? "分类：" + preset.category : ""
      ].filter(Boolean).join(" · ") || "全部文章";
      var name = document.createElement("span");
      name.className = "saved-view-name";
      name.textContent = preset.name;
      var cnt = document.createElement("span");
      cnt.className = "saved-view-count";
      cnt.textContent = "今日 " + presetTodayCount(preset);
      btn.appendChild(name);
      btn.appendChild(cnt);
      var del = document.createElement("button");
      del.type = "button";
      del.className = "saved-view-del";
      del.setAttribute("data-preset-del", preset.id);
      del.setAttribute("aria-label", "删除关注 " + preset.name);
      del.title = "删除关注";
      del.textContent = "×";
      row.appendChild(btn);
      row.appendChild(del);
      presetsList.appendChild(row);
    });
    highlightPresetButtons();
  }

  function applyPreset(preset) {
    if (!preset) return;
    query = preset.query || "";
    kwInclude = preset.include || "";
    kwExclude = preset.exclude || "";
    currentCategory = preset.category || "";
    currentFilter = "all";
    currentPage = 1;
    currentPresetId = preset.id;
    currentRuleId = "";
    if (searchInput) searchInput.value = query;
    if (includeInput) includeInput.value = kwInclude;
    if (excludeInput) excludeInput.value = kwExclude;
    updateToolsUi();
    if (query || kwInclude || kwExclude) {
      runSearch(true);
    } else {
      showPageView();
    }
    setStatus("已应用关注：" + preset.name + "（今日 " + presetTodayCount(preset) + " 条）");
  }

  function applySiteRule(btn) {
    if (!btn) return;
    query = "";
    kwInclude = btn.getAttribute("data-include") || "";
    kwExclude = btn.getAttribute("data-exclude") || "";
    currentCategory = btn.getAttribute("data-category") || "";
    currentFilter = "all";
    currentPage = 1;
    currentPresetId = "";
    currentRuleId = btn.getAttribute("data-rule-id") || "";
    if (searchInput) searchInput.value = "";
    if (includeInput) includeInput.value = kwInclude;
    if (excludeInput) excludeInput.value = kwExclude;
    updateToolsUi();
    runSearch(true);
  }

  function savePreset() {
    if (!query && !kwInclude && !kwExclude && !currentCategory) {
      setPresetHint("当前没有筛选条件：先输入关键词、包含/屏蔽词或选择分类，再保存为关注。");
      return;
    }
    var parts = [];
    if (query) parts.push(query);
    if (kwInclude) parts.push(kwInclude);
    if (currentCategory) parts.push(currentCategory);
    var defaultName = parts.join(" · ").slice(0, 24) || "我的关注";
    var name = prompt("给这个关注起个名字：", defaultName);
    if (name === null) return;
    name = name.trim();
    if (!name) { setPresetHint("名称不能为空。"); return; }
    var existing = null;
    (state.presets || []).forEach(function (p) { if (p.name === name) existing = p; });
    if (existing) {
      if (!confirm("已有关注「" + name + "」，用当前筛选条件覆盖它？")) return;
      existing.query = query;
      existing.include = kwInclude;
      existing.exclude = kwExclude;
      existing.category = currentCategory;
      currentPresetId = existing.id;
    } else {
      var preset = normalizePreset({
        id: "p-" + Date.now().toString(36) + Math.random().toString(36).slice(2, 6),
        name: name,
        query: query,
        include: kwInclude,
        exclude: kwExclude,
        category: currentCategory
      });
      if (!preset) return;
      state.presets.push(preset);
      currentPresetId = preset.id;
    }
    currentRuleId = "";
    saveState();
    loadTodayData();
    renderPresets();
    updateToolsUi();
    setPresetHint("已保存关注「" + name + "」，可在左侧栏一键切换。");
  }

  function resetPresetSelection() {
    currentPresetId = "";
    currentRuleId = "";
    setPresetHint("");
  }

  function setDataStatus(text) {
    if (dataStatus) dataStatus.textContent = text || "";
  }

  function downloadText(filename, text, mime) {
    var blob = new Blob([text], { type: mime || "text/plain;charset=utf-8" });
    var url = URL.createObjectURL(blob);
    var a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL(url); }, 1200);
  }

  function todayStamp() {
    var d = new Date();
    function pad(n) { return String(n).padStart(2, "0"); }
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
  }

  function exportData() {
    var payload = {
      app: "rss-reader",
      version: 1,
      exported_at: new Date().toISOString(),
      read: state.read,
      fav: state.fav,
      later: state.later,
      meta: state.meta,
      presets: state.presets,
      settings: state.settings
    };
    downloadText("rss-reader-data-" + todayStamp() + ".json", JSON.stringify(payload, null, 2), "application/json;charset=utf-8");
    setDataStatus("已导出：" + Object.keys(state.fav).length + " 条收藏、" + Object.keys(state.later).length +
      " 条稍后读、" + (state.presets || []).length + " 个关注。");
  }

  function importDataText(text) {
    var data;
    try { data = JSON.parse(text); } catch (e) { throw new Error("不是有效的 JSON 文件"); }
    var raw = data && data.state && typeof data.state === "object" ? data.state : data;
    if (!raw || typeof raw !== "object") throw new Error("文件内容为空");
    var hasAny = ["read", "fav", "later", "meta"].some(function (k) { return raw[k] && typeof raw[k] === "object"; }) ||
      (Array.isArray(raw.presets) && raw.presets.length > 0);
    if (!hasAny) throw new Error("没有找到阅读数据（read / fav / later / meta / presets）");
    if (!confirm("合并导入这份数据？本机已有的收藏、稍后读和已读状态会保留，相同条目会合并。")) return false;
    var added = { fav: 0, later: 0, read: 0, presets: 0 };
    ["read", "fav", "later", "meta"].forEach(function (k) {
      if (!raw[k] || typeof raw[k] !== "object" || Array.isArray(raw[k])) return;
      Object.keys(raw[k]).forEach(function (url) {
        if (!(url in state[k])) {
          state[k][url] = raw[k][url];
          if (k === "fav" || k === "later" || k === "read") added[k]++;
        }
      });
    });
    Object.keys(state.fav).forEach(function (url) { if (state.meta[url]) return; if (raw.meta && raw.meta[url]) state.meta[url] = raw.meta[url]; });
    if (Array.isArray(raw.presets)) {
      raw.presets.forEach(function (p) {
        var n = normalizePreset(p);
        if (!n) return;
        var dup = (state.presets || []).some(function (x) { return x.id === n.id || x.name === n.name; });
        if (!dup) { state.presets.push(n); added.presets++; }
      });
    }
    if (raw.settings) state.settings = normalizeSettings(raw.settings);
    saveState();
    applySettings();
    renderPresets();
    loadTodayData().then(renderPresets);
    refreshCurrentView(true);
    setDataStatus("导入完成：新增收藏 " + added.fav + " 条、稍后读 " + added.later + " 条、已读 " + added.read + " 条、关注 " + added.presets + " 个。");
    return true;
  }

  function escapeHtmlText(value) {
    return String(value || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function bookmarkListHtml() {
    var stamp = Math.floor(Date.now() / 1000);
    function attr(value) {
      return escapeHtmlText(value).replace(/\n/g, " ");
    }
    function folder(kind, title) {
      var items = [];
      Object.keys(state[kind] || {}).forEach(function (url) {
        var it = state.meta[url];
        if (it && it.url) items.push(it);
      });
      items.sort(function (a, b) { return (b.published || 0) - (a.published || 0); });
      var rows = items.map(function (it) {
        var added = Number(state[kind][it.url]) > 0 ? Math.floor(Number(state[kind][it.url]) / 1000) : stamp;
        var tags = [it.source, it.category].filter(Boolean).join(",");
        return '        <DT><A HREF="' + attr(it.url) + '" ADD_DATE="' + added + '"' +
          (tags ? ' TAGS="' + attr(tags) + '"' : '') + '>' + escapeHtmlText(it.title || it.url) + '</A>' +
          (it.summary ? '\n        <DD>' + escapeHtmlText(it.summary) : '');
      }).join("\n");
      return '    <DT><H3 ADD_DATE="' + stamp + '" LAST_MODIFIED="' + stamp + '">' + escapeHtmlText(title) +
        '（' + items.length + '）</H3>\n    <DL><p>\n' + rows + (rows ? '\n' : '') + '    </DL><p>';
    }
    return '<!DOCTYPE NETSCAPE-Bookmark-file-1>\n' +
      '<!-- This is an automatically generated file. It will be read and overwritten. DO NOT EDIT! -->\n' +
      '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">\n' +
      '<TITLE>RSS 读报 · 书签清单</TITLE>\n' +
      '<H1>RSS 读报 · 书签清单</H1>\n' +
      '<DL><p>\n' +
      folder("fav", "收藏") + '\n' +
      folder("later", "稍后读") + '\n' +
      '</DL><p>\n';
  }

  function downloadBookmarkList() {
    downloadText("rss-reader-bookmarks-" + todayStamp() + ".html", bookmarkListHtml(), "text/html;charset=utf-8");
    setDataStatus("已生成书签文件（可导入浏览器）：收藏 " + Object.keys(state.fav).length + " 条、稍后读 " + Object.keys(state.later).length + " 条。");
  }

  function applySettings() {
    var s = normalizeSettings(state.settings);
    var html = document.documentElement;
    html.setAttribute("data-font", s.font);
    html.setAttribute("data-density", s.density);
    var dark = s.theme === "dark" || (s.theme === "auto" && window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
    html.setAttribute("data-theme", dark ? "dark" : "light");
    Array.prototype.forEach.call(document.querySelectorAll(".appearance-btn"), function (btn) {
      var on = s[btn.getAttribute("data-setting")] === btn.getAttribute("data-value");
      btn.classList.toggle("is-active", on);
      btn.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }

  function setSetting(key, value) {
    var s = normalizeSettings(state.settings);
    if (key === "font" && (value === "sm" || value === "md" || value === "lg")) s.font = value;
    else if (key === "density" && (value === "comfortable" || value === "compact")) s.density = value;
    else if (key === "theme" && (value === "auto" || value === "light" || value === "dark")) s.theme = value;
    else return;
    state.settings = s;
    saveState();
    applySettings();
  }

  function toggleMap(kind, url) {
    if (!state[kind] || typeof state[kind] !== "object") state[kind] = {};
    if (state[kind][url]) delete state[kind][url];
    else state[kind][url] = Date.now();
  }

  function cleanupMeta(url) {
    if (!isOn("fav", url) && !isOn("later", url)) delete state.meta[url];
  }

  function syncMeta(item) {
    if (!item || !item.url) return;
    state.meta[item.url] = item;
  }

  function updateButton(btn, act, on) {
    btn.setAttribute("aria-pressed", on ? "true" : "false");
    if (act === "later") btn.textContent = on ? "已稍后读" : "稍后读";
    else if (act === "fav") btn.textContent = on ? "已收藏" : "收藏";
    else if (act === "read") btn.textContent = on ? "标为未读" : "标为已读";
  }

  function syncItemElement(el) {
    if (!el) return;
    var url = el.getAttribute("data-url") || "";
    if (!url) return;
    var read = isOn("read", url);
    var fav = isOn("fav", url);
    var later = isOn("later", url);
    el.classList.toggle("is-read", read);
    Array.prototype.forEach.call(el.querySelectorAll(".item-act"), function (btn) {
      var act = btn.getAttribute("data-act");
      var on = act === "read" ? read : (act === "fav" ? fav : (act === "later" ? later : false));
      updateButton(btn, act, on);
    });
  }

  function buildActionButtons() {
    var wrap = document.createElement("div");
    wrap.className = "item-actions";
    wrap.setAttribute("role", "group");
    wrap.setAttribute("aria-label", "阅读操作");
    [["later", "稍后读"], ["fav", "收藏"], ["read", "标为已读"]].forEach(function (pair) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "item-act";
      b.setAttribute("data-act", pair[0]);
      b.setAttribute("aria-pressed", "false");
      b.textContent = pair[1];
      wrap.appendChild(b);
    });
    return wrap;
  }

  function buildItemEl(item, terms) {
    var el = document.createElement("article");
    el.className = "item";
    el.setAttribute("data-url", item.url);
    el.setAttribute("data-title", item.title);
    if (item.titleOriginal) el.setAttribute("data-title-original", item.titleOriginal);
    el.setAttribute("data-source", item.source);
    el.setAttribute("data-category", item.category || "");
    el.setAttribute("data-summary", item.summary || "");
    if (item.summaryOriginal) el.setAttribute("data-summary-original", item.summaryOriginal);
    el.setAttribute("data-published", String(item.published || 0));
    el.setAttribute("data-date", item.date || "");
    el.setAttribute("data-also", (item.also || []).join("、"));

    var meta = document.createElement("div");
    meta.className = "item-meta";
    var dot = document.createElement("span");
    dot.className = "unread-dot";
    dot.setAttribute("aria-label", "未读");
    meta.appendChild(dot);
    var src = document.createElement("span");
    src.className = "chip";
    src.textContent = item.source || "";
    meta.appendChild(src);
    if (item.category) {
      var cat = document.createElement("span");
      cat.className = "chip chip-cat";
      cat.textContent = item.category;
      meta.appendChild(cat);
    }
    if (item.also && item.also.length) {
      var reports = document.createElement("span");
      reports.className = "chip chip-reports";
      reports.textContent = "共 " + (item.also.length + 1) + " 家报道";
      meta.appendChild(reports);
    }
    var time = document.createElement("time");
    time.className = "item-time";
    time.textContent = item.date || "";
    meta.appendChild(time);
    el.appendChild(meta);

    var h2 = document.createElement("h2");
    h2.className = "item-title";
    var a = document.createElement("a");
    a.href = item.url;
    a.target = "_blank";
    a.rel = "noopener noreferrer nofollow";
    if (item.titleOriginal && item.titleOriginal !== item.title) a.title = item.titleOriginal;
    highlightInto(a, item.title, terms);
    h2.appendChild(a);
    el.appendChild(h2);

    if (item.summary) {
      var p = document.createElement("p");
      p.className = "item-summary";
      if (item.summaryOriginal && item.summaryOriginal !== item.summary) p.title = item.summaryOriginal;
      highlightInto(p, item.summary, terms);
      el.appendChild(p);
    }
    if (item.also && item.also.length) {
      var also = document.createElement("p");
      also.className = "item-also";
      also.textContent = "其他来源：" + item.also.join("、");
      el.appendChild(also);
    }
    el.appendChild(buildActionButtons());
    syncItemElement(el);
    return el;
  }

  function updateCounts() {
    var unread = 0;
    if (currentMode === "page") {
      pageItems.forEach(function (el) {
        if (!isOn("read", el.getAttribute("data-url") || "")) unread++;
      });
    } else {
      currentResults.forEach(function (it) {
        if (!isOn("read", it.url)) unread++;
      });
    }
    var favCount = Object.keys(state.fav).length;
    var laterCount = Object.keys(state.later).length;
    Array.prototype.forEach.call(document.querySelectorAll("[data-count]"), function (el) {
      var k = el.getAttribute("data-count");
      el.textContent = k === "unread" ? String(unread) : (k === "fav" ? String(favCount) : (k === "later" ? String(laterCount) : "0"));
    });
  }

  function updateToolsUi() {
    if (clearBtn) {
      var hasInput = searchInput && searchInput.value.trim() !== "";
      clearBtn.hidden = !(query || kwInclude || kwExclude || currentCategory || currentFilter !== "all" || hasInput);
    }
    Array.prototype.forEach.call(document.querySelectorAll(".filter-tab"), function (tab) {
      var on = tab.getAttribute("data-filter") === currentFilter;
      tab.classList.toggle("is-active", on);
      tab.setAttribute("aria-pressed", on ? "true" : "false");
    });
    Array.prototype.forEach.call(document.querySelectorAll(".category-tab"), function (tab) {
      var on = (tab.getAttribute("data-category") || "") === currentCategory;
      tab.classList.toggle("is-active", on);
      tab.setAttribute("aria-pressed", on ? "true" : "false");
    });
    var activeCount = 0;
    if (currentFilter !== "all") activeCount++;
    if (currentCategory) activeCount++;
    if (kwInclude) activeCount++;
    if (kwExclude) activeCount++;
    if (filterToggle) filterToggle.classList.toggle("is-active", activeCount > 0);
    if (filterBadge) {
      filterBadge.textContent = String(activeCount);
      filterBadge.hidden = activeCount === 0;
    }
    highlightPresetButtons();
  }

  function applyPageHighlights(terms) {
    pageItems.forEach(function (el) {
      var titleLink = el.querySelector(".item-title a");
      var summaryEl = el.querySelector(".item-summary");
      var title = el.getAttribute("data-title") || "";
      var summary = el.getAttribute("data-summary") || "";
      if (titleLink) highlightInto(titleLink, title, terms);
      if (summaryEl) highlightInto(summaryEl, summary, terms);
    });
  }

  function applyPageFilter() {
    currentMode = "page";
    if (digestItems) digestItems.hidden = false;
    if (readerResults) readerResults.hidden = true;
    setHeading(origHeading, origSub);

    var incTerms = parseTerms(kwInclude);
    var excTerms = parseTerms(kwExclude);
    var filtering = currentFilter === "unread" || currentCategory !== "" || incTerms.length > 0 || excTerms.length > 0;
    var visible = 0;

    pageItems.forEach(function (el) {
      var item = metaFromEl(el);
      var ok = categoryMatches(item) && itemMatches(item, [], incTerms, excTerms);
      if (currentFilter === "unread" && isOn("read", item.url)) ok = false;
      el.hidden = !ok;
      if (ok) visible++;
    });
    applyPageHighlights(activeHighlightTerms());

    var pager = digestItems ? digestItems.querySelector(":scope > .pager") : null;
    if (pager) pager.hidden = filtering;
    var empty = $("page-filter-empty");
    if (empty) empty.hidden = !(filtering && pageItems.length > 0 && visible === 0);

    if (filtering && pageItems.length > 0) {
      setStatus("当前页筛选：显示 " + visible + " / " + pageItems.length + " 条" +
        (currentCategory ? " · 分类：" + currentCategory : "") +
        "；输入关键词搜索可查全部历史文章。");
    } else if (pageItems.length > 0) {
      setStatus("已读、收藏与稍后读保存在本机浏览器；输入关键词可搜索全部历史文章。");
    } else {
      setStatus("已读、收藏与稍后读保存在本机浏览器；输入关键词可搜索全部历史文章。");
    }
    updateCounts();
    updateToolsUi();
  }

  function savedItems(kind) {
    var result = [];
    Object.keys(state[kind] || {}).forEach(function (url) {
      var item = state.meta[url];
      if (item && item.url) result.push(item);
    });
    var incTerms = parseTerms(kwInclude);
    var excTerms = parseTerms(kwExclude);
    result = result.filter(function (it) {
      return categoryMatches(it) && itemMatches(it, [], incTerms, excTerms);
    });
    result.sort(function (a, b) {
      return (b.published || 0) - (a.published || 0);
    });
    return result;
  }

  function makePager(totalPages, page) {
    var nav = document.createElement("nav");
    nav.className = "pager";
    nav.setAttribute("aria-label", "分页导航");
    var pages = document.createElement("div");
    pages.className = "pager-pages";

    function go(n) {
      currentPage = n;
      renderClientResultsList();
      var top = $("content-head");
      if (top && top.scrollIntoView) top.scrollIntoView({ behavior: "smooth", block: "start" });
    }

    function btnEl(label, target, disabled, ariaLabel) {
      if (disabled) {
        var span = document.createElement("span");
        span.className = "pg-btn disabled";
        span.setAttribute("aria-disabled", "true");
        span.textContent = label;
        return span;
      }
      var b = document.createElement("button");
      b.type = "button";
      b.className = "pg-btn";
      if (ariaLabel) b.setAttribute("aria-label", ariaLabel);
      b.textContent = label;
      b.addEventListener("click", function () { go(target); });
      return b;
    }

    pages.appendChild(btnEl("‹ 上一页", page - 1, page <= 1, "上一页"));
    var nums = document.createElement("span");
    nums.className = "pager-nums";
    var set = {};
    [1, totalPages, page - 1, page, page + 1].forEach(function (n) {
      if (n >= 1 && n <= totalPages) set[n] = true;
    });
    var ordered = Object.keys(set).map(Number).sort(function (a, b) { return a - b; });
    var last = 0;
    ordered.forEach(function (n) {
      if (last && n - last > 1) {
        var ell = document.createElement("span");
        ell.className = "pg-ellipsis";
        ell.textContent = "…";
        nums.appendChild(ell);
      }
      if (n === page) {
        var cur = document.createElement("span");
        cur.className = "pg-num cur";
        cur.setAttribute("aria-current", "page");
        cur.textContent = String(n);
        nums.appendChild(cur);
      } else {
        var b = document.createElement("button");
        b.type = "button";
        b.className = "pg-num";
        b.setAttribute("aria-label", "第 " + n + " 页");
        b.textContent = String(n);
        b.addEventListener("click", function () { go(n); });
        nums.appendChild(b);
      }
      last = n;
    });
    pages.appendChild(nums);
    pages.appendChild(btnEl("下一页 ›", page + 1, page >= totalPages, "下一页"));
    nav.appendChild(pages);

    var jump = document.createElement("form");
    jump.className = "pager-jump";
    var label = document.createElement("label");
    label.textContent = "前往第";
    var input = document.createElement("input");
    input.type = "number";
    input.min = "1";
    input.max = String(totalPages);
    input.step = "1";
    input.placeholder = "页码";
    input.setAttribute("aria-label", "输入页码");
    var totalText = document.createElement("span");
    totalText.className = "pg-total";
    totalText.textContent = "页 / 共 " + totalPages + " 页";
    var submit = document.createElement("button");
    submit.type = "submit";
    submit.textContent = "跳转";
    jump.appendChild(label);
    jump.appendChild(input);
    jump.appendChild(totalText);
    jump.appendChild(submit);
    jump.addEventListener("submit", function (e) {
      e.preventDefault();
      var n = parseInt(input.value, 10);
      if (isNaN(n)) { input.focus(); return; }
      n = Math.min(Math.max(1, n), totalPages);
      go(n);
    });
    nav.appendChild(jump);
    return nav;
  }

  function renderClientResultsList() {
    if (!readerResults) return;
    if (digestItems) digestItems.hidden = true;
    readerResults.hidden = false;
    var total = currentResults.length;
    var totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
    currentPage = Math.min(Math.max(1, currentPage), totalPages);
    var start = (currentPage - 1) * PAGE_SIZE;
    var slice = currentResults.slice(start, start + PAGE_SIZE);
    var terms = activeHighlightTerms();

    readerResults.innerHTML = "";
    if (!slice.length) {
      var empty = document.createElement("p");
      empty.className = "empty";
      empty.textContent = currentEmptyText || "没有符合条件的文章。";
      readerResults.appendChild(empty);
    } else {
      slice.forEach(function (item) {
        readerResults.appendChild(buildItemEl(item, terms));
      });
      if (totalPages > 1) readerResults.appendChild(makePager(totalPages, currentPage));
    }

    var isSearch = currentMode === "search";
    var title = isSearch ? "搜索结果" : (currentFilter === "fav" ? "收藏" : "稍后读");
    var parts = [total + " 条"];
    if (total > PAGE_SIZE) parts.push("第 " + currentPage + " / " + totalPages + " 页");
    if (isSearch && query) parts.push("关键词：" + query);
    if (currentCategory) parts.push("分类：" + currentCategory);
    if (kwInclude) parts.push("包含：" + kwInclude);
    if (kwExclude) parts.push("屏蔽：" + kwExclude);
    setHeading(title, parts.join(" · "));

    if (isSearch) {
      var loaded = total ? "找到 " + total + " 条匹配文章。" : "没有找到匹配文章。";
      setStatus(loaded + " 已读、收藏与稍后读保存在本机浏览器。");
    } else {
      setStatus("已读、收藏与稍后读保存在本机浏览器；点击文章标题会自动标为已读。");
    }
    updateCounts();
    updateToolsUi();
  }

  function searchResultsNow() {
    var qTerms = parseTerms(query);
    var incTerms = parseTerms(kwInclude);
    var excTerms = parseTerms(kwExclude);
    var list = allSearchItems || [];
    return list.filter(function (item) {
      if (!categoryMatches(item)) return false;
      if (!itemMatches(item, qTerms, incTerms, excTerms)) return false;
      if (currentFilter === "unread" && isOn("read", item.url)) return false;
      if (currentFilter === "fav" && !isOn("fav", item.url)) return false;
      if (currentFilter === "later" && !isOn("later", item.url)) return false;
      return true;
    });
  }

  function refreshSearchResults(resetPage) {
    currentMode = "search";
    if (resetPage) currentPage = 1;
    currentResults = searchResultsNow();
    currentEmptyText = "没有找到匹配的文章，试试更短的关键词或清空筛选。";
    renderClientResultsList();
  }

  function refreshSaved(resetPage) {
    currentMode = "saved";
    if (resetPage) currentPage = 1;
    currentResults = savedItems(currentFilter);
    currentEmptyText = currentFilter === "fav"
      ? "还没有收藏的文章。点击文章下方的「收藏」即可加入这里。"
      : "还没有稍后读的文章。点击文章下方的「稍后读」即可加入这里。";
    renderClientResultsList();
  }

  function loadSearchIndex() {
    if (allSearchItems) return Promise.resolve(allSearchItems);
    if (indexPromise) return indexPromise;
    var ver = searchVer || String(Date.now());
    setStatus("正在加载搜索索引…");
    indexPromise = fetch(root + "search/index.json?v=" + encodeURIComponent(ver))
      .then(function (res) {
        if (!res.ok) throw new Error("HTTP " + res.status);
        return res.json();
      })
      .then(function (manifest) {
        var months = (manifest && (manifest.parts || manifest.months)) || [];
        var all = [];
        var idx = 0;
        function loadBatch() {
          if (idx >= months.length) return Promise.resolve();
          var batch = months.slice(idx, idx + 4);
          idx += 4;
          return Promise.all(batch.map(function (m) {
            return fetch(root + "search/" + m.file + "?v=" + encodeURIComponent(ver))
              .then(function (r) {
                if (!r.ok) throw new Error("HTTP " + r.status);
                return r.json();
              });
          })).then(function (groups) {
            groups.forEach(function (rows) {
              if (Array.isArray(rows)) rows.forEach(function (x) { all.push(metaFromIndex(x)); });
            });
            return loadBatch();
          });
        }
        return loadBatch().then(function () {
          all.sort(function (a, b) { return (b.published || 0) - (a.published || 0); });
          allSearchItems = all;
          return all;
        });
      })
      .catch(function (err) {
        indexPromise = null;
        throw err;
      });
    return indexPromise;
  }

  async function runSearch(resetPage) {
    currentMode = "search";
    if (digestItems) digestItems.hidden = true;
    if (readerResults) readerResults.hidden = false;
    if (resetPage) currentPage = 1;
    if (!allSearchItems) {
      if (headingEl) headingEl.textContent = "搜索结果";
      if (subEl) subEl.textContent = "正在加载搜索索引…";
      if (readerResults) {
        readerResults.innerHTML = "";
        var loading = document.createElement("p");
        loading.className = "empty";
        loading.textContent = "正在加载全站搜索索引…";
        readerResults.appendChild(loading);
      }
    }
    try {
      await loadSearchIndex();
      refreshSearchResults(resetPage);
    } catch (err) {
      currentResults = [];
      currentEmptyText = "搜索索引暂时不可用：" + (err && err.message ? err.message : "读取失败");
      renderClientResultsList();
    }
  }

  function showPageView() {
    currentMode = "page";
    if (digestItems) digestItems.hidden = false;
    if (readerResults) readerResults.hidden = true;
    applyPageFilter();
  }

  function setFilter(kind) {
    resetPresetSelection();
    currentFilter = kind;
    currentPage = 1;
    updateToolsUi();
    if (query) {
      if (allSearchItems) refreshSearchResults(true);
      else runSearch(true);
      return;
    }
    if (kind === "fav" || kind === "later") {
      currentMode = "saved";
      refreshSaved(true);
      return;
    }
    showPageView();
  }

  function setCategory(category) {
    resetPresetSelection();
    currentCategory = category || "";
    currentPage = 1;
    updateToolsUi();
    if (query) {
      if (allSearchItems) refreshSearchResults(true);
      else runSearch(true);
      return;
    }
    if (currentFilter === "fav" || currentFilter === "later") {
      currentMode = "saved";
      refreshSaved(true);
      return;
    }
    showPageView();
  }

  function refreshCurrentView(resetPage) {
    if (query) {
      if (allSearchItems) refreshSearchResults(resetPage);
      else runSearch(resetPage);
      return;
    }
    if (currentFilter === "fav" || currentFilter === "later") {
      currentMode = "saved";
      refreshSaved(resetPage);
      return;
    }
    showPageView();
  }

  function clearAll() {
    resetPresetSelection();
    query = "";
    kwInclude = "";
    kwExclude = "";
    currentFilter = "all";
    currentCategory = "";
    currentPage = 1;
    if (searchInput) searchInput.value = "";
    if (includeInput) includeInput.value = "";
    if (excludeInput) excludeInput.value = "";
    showPageView();
  }

  function submitSearch() {
    resetPresetSelection();
    query = searchInput ? searchInput.value.trim() : "";
    currentPage = 1;
    updateToolsUi();
    if (query) {
      runSearch(true);
    } else if (currentFilter === "fav" || currentFilter === "later") {
      currentMode = "saved";
      refreshSaved(true);
    } else {
      showPageView();
    }
  }

  function markRead(el) {
    if (!el) return;
    var url = el.getAttribute("data-url") || "";
    if (!url || isOn("read", url)) return;
    toggleMap("read", url);
    saveState();
    var all = document.querySelectorAll('.item[data-url]');
    Array.prototype.forEach.call(all, function (x) {
      if ((x.getAttribute("data-url") || "") === url) syncItemElement(x);
    });
    updateCounts();
    if (currentMode === "page" && currentFilter === "unread") applyPageFilter();
    else if (currentMode === "search" && (currentFilter === "unread" || currentFilter === "fav" || currentFilter === "later")) refreshSearchResults(false);
    else if (currentMode === "saved") refreshSaved(false);
  }

  function handleAction(act, el) {
    var item = metaFromEl(el);
    if (!item.url) return;
    if (act === "read") {
      toggleMap("read", item.url);
    } else if (act === "fav") {
      toggleMap("fav", item.url);
      if (isOn("fav", item.url)) syncMeta(item);
      else cleanupMeta(item.url);
    } else if (act === "later") {
      toggleMap("later", item.url);
      if (isOn("later", item.url)) syncMeta(item);
      else cleanupMeta(item.url);
    } else {
      return;
    }
    saveState();
    Array.prototype.forEach.call(document.querySelectorAll('.item[data-url]'), function (x) {
      if ((x.getAttribute("data-url") || "") === item.url) syncItemElement(x);
    });
    refreshCurrentView(false);
  }

  document.addEventListener("click", function (e) {
    var target = e.target;
    if (!target || !target.closest) return;
    var actBtn = target.closest(".item-act");
    if (actBtn) {
      var itemEl = actBtn.closest(".item");
      if (!itemEl) return;
      e.preventDefault();
      handleAction(actBtn.getAttribute("data-act"), itemEl);
      return;
    }
    var link = target.closest(".item-title a");
    if (link) {
      var row = link.closest(".item");
      if (row) markRead(row);
    }
  });

  if (searchForm) {
    searchForm.addEventListener("submit", function (e) {
      e.preventDefault();
      submitSearch();
    });
  }
  if (searchInput) {
    searchInput.addEventListener("input", function () {
      resetPresetSelection();
      var v = searchInput.value.trim();
      updateToolsUi();
      if (!v && query) {
        query = "";
        currentPage = 1;
        if (currentFilter === "fav" || currentFilter === "later") {
          currentMode = "saved";
          refreshSaved(true);
        } else {
          showPageView();
        }
      }
    });
  }
  if (clearBtn) clearBtn.addEventListener("click", clearAll);

  var kwTimer = null;
  function onKeywordInput() {
    resetPresetSelection();
    kwInclude = includeInput ? includeInput.value.trim() : "";
    kwExclude = excludeInput ? excludeInput.value.trim() : "";
    updateToolsUi();
    if (kwTimer) clearTimeout(kwTimer);
    kwTimer = setTimeout(function () {
      currentPage = 1;
      refreshCurrentView(true);
    }, 180);
  }
  if (includeInput) includeInput.addEventListener("input", onKeywordInput);
  if (excludeInput) excludeInput.addEventListener("input", onKeywordInput);

  Array.prototype.forEach.call(document.querySelectorAll(".filter-tab"), function (tab) {
    tab.addEventListener("click", function () {
      setFilter(tab.getAttribute("data-filter") || "all");
    });
  });

  Array.prototype.forEach.call(document.querySelectorAll(".category-tab"), function (tab) {
    tab.addEventListener("click", function () {
      setCategory(tab.getAttribute("data-category") || "");
    });
  });

  if (presetSaveBtn) presetSaveBtn.addEventListener("click", savePreset);

  if (presetsList) {
    presetsList.addEventListener("click", function (e) {
      var del = e.target.closest ? e.target.closest("[data-preset-del]") : null;
      if (del) {
        var id = del.getAttribute("data-preset-del");
        var target = null;
        (state.presets || []).forEach(function (p) { if (p.id === id) target = p; });
        if (target && confirm("删除关注「" + target.name + "」？")) {
          state.presets = state.presets.filter(function (p) { return p.id !== id; });
          if (currentPresetId === id) resetPresetSelection();
          saveState();
          renderPresets();
          updateToolsUi();
          setPresetHint("已删除关注「" + target.name + "」。");
        }
        return;
      }
      var btn = e.target.closest ? e.target.closest(".saved-view-btn") : null;
      if (!btn) return;
      var pid = btn.getAttribute("data-preset-id");
      var preset = null;
      (state.presets || []).forEach(function (p) { if (p.id === pid) preset = p; });
      applyPreset(preset);
    });
  }

  if (rulesList) {
    rulesList.addEventListener("click", function (e) {
      var btn = e.target.closest ? e.target.closest(".site-rule-btn") : null;
      if (btn) applySiteRule(btn);
    });
  }

  var exportBtn = $("btn-export-data");
  if (exportBtn) exportBtn.addEventListener("click", exportData);
  var importBtn = $("btn-import-data");
  if (importBtn && importFile) importBtn.addEventListener("click", function () {
    importFile.value = "";
    importFile.click();
  });
  if (importFile) importFile.addEventListener("change", function () {
    var file = importFile.files && importFile.files[0];
    if (!file) return;
    var reader = new FileReader();
    reader.onload = function () {
      try {
        importDataText(String(reader.result || ""));
      } catch (err) {
        setDataStatus("导入失败：" + (err && err.message ? err.message : "文件读取失败"));
      }
      importFile.value = "";
    };
    reader.onerror = function () {
      setDataStatus("导入失败：无法读取文件");
      importFile.value = "";
    };
    reader.readAsText(file);
  });
  var bookmarkBtn = $("btn-bookmark-list");
  if (bookmarkBtn) bookmarkBtn.addEventListener("click", downloadBookmarkList);

  Array.prototype.forEach.call(document.querySelectorAll(".appearance-btn"), function (btn) {
    btn.addEventListener("click", function () {
      setSetting(btn.getAttribute("data-setting"), btn.getAttribute("data-value"));
    });
  });
  if (window.matchMedia) {
    var darkMedia = window.matchMedia("(prefers-color-scheme: dark)");
    var onDarkChange = function () {
      if (normalizeSettings(state.settings).theme === "auto") applySettings();
    };
    if (darkMedia.addEventListener) darkMedia.addEventListener("change", onDarkChange);
    else if (darkMedia.addListener) darkMedia.addListener(onDarkChange);
  }

  function setFilterPanel(open) {
    if (!filterPanel || !filterToggle) return;
    filterPanel.hidden = !open;
    filterToggle.setAttribute("aria-expanded", open ? "true" : "false");
  }
  if (filterToggle && filterPanel) {
    filterToggle.addEventListener("click", function (e) {
      e.stopPropagation();
      setFilterPanel(filterPanel.hidden);
    });
    document.addEventListener("click", function (e) {
      if (filterPanel.hidden) return;
      if (filterToggle.contains(e.target) || filterPanel.contains(e.target)) return;
      setFilterPanel(false);
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && !filterPanel.hidden) {
        setFilterPanel(false);
        filterToggle.focus();
      }
    });
  }

  applySettings();
  renderPresets();
  if ((state.presets || []).length) loadTodayData();
  pageItems.forEach(syncItemElement);
  updateToolsUi();
  updateCounts();
  showPageView();
})();